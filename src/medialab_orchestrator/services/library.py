"""Delete what Jellyfin holds, whether or not a medialab job put it there.

Jellyfin names files by their host path; the same files are reached here
through the media mount. The plan resolves each one, refuses what it cannot
place with certainty, and lists every file that would go. Executing builds the
plan again and stops when it differs from the one the user confirmed.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from fastapi import status as fastapi_status
from medialab_contracts import (
    MEDIA_TYPE_SUBDIRS,
    LibraryDeleteRequest,
    LibraryDeleteResult,
    LibraryDeletionPlan,
    LibraryFile,
    LibrarySelection,
    LibraryTitle,
    MediaType,
    WatchlistKind,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.deletion import (
    PLACED_STATUSES,
    SCAN_UPDATE_DELETED,
    prune_empty_parents,
    remove_path,
)
from medialab_orchestrator.services.rename import VIDEO_EXTENSIONS
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob, WatchlistStore

_PATH_SEPARATORS = re.compile(r"[\\/]+")
_COMPANION_SEPARATORS = (".", "-")
_PREVIEW_IMAGES_SUFFIX = ".trickplay"

NOTHING_SELECTED = "Jellyfin has no files for this."
NOT_IN_MEDIA_FOLDER = "These files are not in medialab's media folder, so it cannot delete them."
SIZE_DIFFERS = (
    "The files do not match what Jellyfin shows. Scan the library in Jellyfin, then try again."
)
PLAN_CHANGED = "The files changed since you looked. Check the list again."


@dataclass(frozen=True)
class _Plan:
    view: LibraryDeletionPlan
    title: LibraryTitle
    root: Path
    targets: list[Path] = field(default_factory=list)
    episodes: list[tuple[int, int]] = field(default_factory=list)
    jobs: list[PipelineJob] = field(default_factory=list)


def media_root(media_type: MediaType) -> Path:
    return Path(config.media_mount_path) / MEDIA_TYPE_SUBDIRS[media_type]


def local_path(host_path: str, media_type: MediaType) -> Path | None:
    """The same file or folder through the media mount, or None when it is not
    there. The part of the host path up to the media type's folder is the host's
    own business; the rest is identical on both sides."""
    # A trailing separator would otherwise name the media type's folder itself.
    parts = [part for part in _PATH_SEPARATORS.split(host_path) if part]
    if ".." in parts:
        return None
    subdir = MEDIA_TYPE_SUBDIRS[media_type]
    for index, part in enumerate(parts[:-1]):
        if part == subdir:
            candidate = media_root(media_type).joinpath(*parts[index + 1 :])
            if candidate.exists():
                return candidate
    return None


def _is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def _covers(folder: Path, path: Path) -> bool:
    return path == folder or folder in path.parents


def _folders_down_to(file: Path, root: Path) -> list[Path]:
    """Every folder between the root and the file, outermost first. A title
    that is itself a folder (a disc rip) counts as one."""
    folders = [parent for parent in file.parents if root in parent.parents]
    return [*reversed(folders), *([file] if file.is_dir() else [])]


def _companions(video: Path) -> list[Path]:
    """The files next to a video that carry its name: subtitles, images, metadata.
    One whose name also starts with another video's longer name is that one's."""
    entries = list(video.parent.iterdir())
    stems = {entry.stem for entry in entries if _is_video(entry)} | {video.stem}

    def owner(name: str) -> str | None:
        owners = [s for s in stems if name.startswith(tuple(s + c for c in _COMPANION_SEPARATORS))]
        return max(owners, key=len, default=None)

    return [e for e in entries if not _is_video(e) and owner(e.name) == video.stem]


def removal_targets(
    videos: list[Path], *, root: Path, kept: list[Path], only_known_videos: bool
) -> list[Path]:
    """What to remove for these videos: the outermost folder that holds nothing
    else, or the video and its companions. ``only_known_videos`` also keeps a
    folder that has a video on disk which is not in the selection."""
    targets: list[Path] = []
    selected = set(videos)
    for video in videos:
        if any(_covers(target, video) for target in targets):
            continue
        folder = next(
            (
                f
                for f in _folders_down_to(video, root)
                if not any(_covers(f, path) for path in kept)
                and not (only_known_videos and _other_videos(f, selected))
            ),
            None,
        )
        targets += [folder] if folder is not None else [video, *_companions(video)]
    return targets


def _other_videos(folder: Path, selected: set[Path]) -> bool:
    return any(_is_video(path) and path not in selected for path in folder.rglob("*"))


def _listing(targets: list[Path], root: Path) -> tuple[list[str], int]:
    """Every file, with a folder of preview images as one entry, and the size of all."""
    names: set[str] = set()
    size = 0
    for target in targets:
        for path in [target] if target.is_file() else target.rglob("*"):
            if not path.is_file():
                continue
            size += path.stat().st_size
            previews = next((p for p in path.parents if p.suffix == _PREVIEW_IMAGES_SUFFIX), path)
            names.add(previews.relative_to(root).as_posix())
    return sorted(names), size


def _selected(files: list[LibraryFile], selection: LibrarySelection) -> list[LibraryFile]:
    if selection.season is None:
        return files
    in_season = [f for f in files if f.season == selection.season]
    if selection.episode is None:
        return in_season
    return [f for f in in_season if selection.episode in _episode_numbers(f)]


def _leftover_folder(title: LibraryTitle) -> list[LibraryFile]:
    """The folder of a title whose videos are gone. Jellyfin lists it for as
    long as the metadata files are there."""
    folder = local_path(title.path, title.media_type)
    if folder is None or not folder.is_dir() or _other_videos(folder, set()):
        return []
    return [LibraryFile(path=title.path)]


def _episode_numbers(file: LibraryFile) -> range:
    if file.episode is None:
        return range(0)
    return range(file.episode, max(file.episode, file.episode_end or 0) + 1)


def _placed_paths(job: PipelineJob) -> list[Path]:
    """A movie from before placed files were recorded has only its folder."""
    if not job.placed_paths and job.media_type is MediaType.MOVIE and job.dest_path:
        return [Path(job.dest_path)]
    return [Path(path) for path in job.placed_paths]


def _remaining(job: PipelineJob, targets: list[Path]) -> list[Path]:
    return [p for p in _placed_paths(job) if not any(_covers(t, p) for t in targets)]


class LibraryService:
    def __init__(
        self,
        *,
        store: JobStore,
        watchlist: WatchlistStore,
        torrent_client: TorrentDownloaderClient,
        jellyfin_client: JellyfinClient,
    ) -> None:
        self._store = store
        self._watchlist = watchlist
        self._torrent = torrent_client
        self._jellyfin = jellyfin_client

    async def plan(self, selection: LibrarySelection) -> LibraryDeletionPlan:
        return (await self._build(selection)).view

    async def _build(self, selection: LibrarySelection) -> _Plan:
        found = await self._jellyfin.library_title_files(selection.item_id)
        titles = (await self._jellyfin.library_titles()).titles
        return await asyncio.to_thread(self._resolve, selection, found.title, found.files, titles)

    def _resolve(
        self,
        selection: LibrarySelection,
        title: LibraryTitle,
        files: list[LibraryFile],
        titles: list[LibraryTitle],
    ) -> _Plan:
        root = media_root(title.media_type)
        view = LibraryDeletionPlan(
            item_id=selection.item_id,
            season=selection.season,
            episode=selection.episode,
            title=title.title,
            media_type=title.media_type,
            tmdb_id=title.tmdb_id,
            following=self._following(title),
        )

        def refuse(reason: str) -> _Plan:
            return _Plan(view=view.model_copy(update={"refused": reason}), title=title, root=root)

        chosen = _selected(files, selection)
        if not chosen and selection.season is None:
            chosen = _leftover_folder(title)
        if not chosen:
            return refuse(NOTHING_SELECTED)
        located = [(f, local_path(f.path, title.media_type)) for f in chosen]
        present = [(f, path) for f, path in located if path is not None]
        if not present:
            return refuse(NOT_IN_MEDIA_FOLDER)
        if any(p.is_file() and f.size_bytes not in (0, p.stat().st_size) for f, p in present):
            return refuse(SIZE_DIFFERS)

        videos = list(dict.fromkeys(path for _, path in present))
        others = [t.path for t in titles if t.item_id != title.item_id]
        others += [f.path for f in files if f not in chosen]
        kept = [p for path in others if (p := local_path(path, title.media_type))]
        kept = [path for path in kept if path not in videos]
        targets = removal_targets(
            videos, root=root, kept=kept, only_known_videos=selection.season is not None
        )
        names, size = _listing(targets, root)
        jobs = [
            job
            for job in self._store.list_jobs()
            if job.status in PLACED_STATUSES
            and len(_remaining(job, targets)) < len(_placed_paths(job))
        ]
        fingerprint = hashlib.sha256("\n".join([*names, str(size)]).encode()).hexdigest()
        return _Plan(
            view=view.model_copy(
                update={
                    "files": names,
                    "size_bytes": size,
                    "torrent": any(self._torrent_goes(job, targets) for job in jobs),
                    "fingerprint": fingerprint,
                }
            ),
            title=title,
            root=root,
            targets=targets,
            episodes=[
                (f.season, e) for f in chosen if f.season is not None for e in _episode_numbers(f)
            ],
            jobs=jobs,
        )

    def _following(self, title: LibraryTitle) -> bool:
        if title.media_type is not MediaType.SHOW or title.tmdb_id is None:
            return False
        item = self._watchlist.get(MediaType.SHOW, title.tmdb_id)
        return item is not None and item.kind is WatchlistKind.FOLLOWING

    @staticmethod
    def _torrent_goes(job: PipelineJob, targets: list[Path]) -> bool:
        """Only once nothing of the job is left: a pack stays for its other episodes."""
        return (
            job.torrent_hash is not None
            and job.seeding_removed_at is None
            and not _remaining(job, targets)
        )

    async def delete(self, request: LibraryDeleteRequest) -> LibraryDeleteResult:
        plan = await self._build(request)
        refusal = plan.view.refused
        if refusal is None and plan.view.fingerprint != request.fingerprint:
            refusal = PLAN_CHANGED
        if refusal is not None:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail=refusal,
            )
        # First, so the next check cannot fetch an episode while it is going.
        self._keep_from_returning(plan, stop_following=request.stop_following)
        for job in plan.jobs:
            if job.torrent_hash and self._torrent_goes(job, plan.targets):
                await self._torrent.remove_transfer(job.torrent_hash, delete_files=True)
        await asyncio.to_thread(self._remove, plan)
        self._update_jobs(plan)
        await self._tell_jellyfin(plan.title)
        app_logger.info("Deleted %d library files", len(plan.view.files))
        return LibraryDeleteResult(
            title=plan.view.title,
            files_removed=len(plan.view.files),
            bytes_freed=plan.view.size_bytes,
        )

    def _keep_from_returning(self, plan: _Plan, *, stop_following: bool) -> None:
        tmdb_id = plan.title.tmdb_id
        if not plan.view.following or tmdb_id is None:
            return
        if stop_following:
            self._watchlist.unfollow(tmdb_id)
        else:
            self._watchlist.ignore_episodes(tmdb_id, plan.episodes)

    @staticmethod
    def _remove(plan: _Plan) -> None:
        for target in plan.targets:
            try:
                remove_path(target, plan.root)
                prune_empty_parents(target, plan.root)
            except OSError as exc:
                raise AppException(
                    status_code=fastapi_status.HTTP_500_INTERNAL_SERVER_ERROR,
                    code=ErrorCode.PERMISSION_DENIED,
                    detail=f"Could not delete {target.name}; it may be playing. Try again later.",
                ) from exc

    def _update_jobs(self, plan: _Plan) -> None:
        for job in plan.jobs:
            remaining = _remaining(job, plan.targets)
            if remaining:
                self._store.update_job(job.id, placed_paths=[str(path) for path in remaining])
                continue
            self._store.update_job(
                job.id,
                status=JobStatus.DELETED,
                last_error=None,
                deleted_at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
            self._watchlist.ignore_submission_for_job(job.id)

    async def _tell_jellyfin(self, title: LibraryTitle) -> None:
        """The files are gone either way; Jellyfin's own scan catches up if this fails."""
        try:
            await self._jellyfin.scan(path=title.path, update_type=SCAN_UPDATE_DELETED)
        except AppException as exc:
            app_logger.warning("Jellyfin was not told about a deletion: %s", exc.detail)

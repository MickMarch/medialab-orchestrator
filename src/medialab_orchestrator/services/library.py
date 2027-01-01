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
from collections.abc import Callable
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
    LibraryFilesResponse,
    LibrarySelection,
    LibraryTitle,
    MediaType,
    WatchlistKind,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.clients.jellyfin import SCAN_UPDATE_DELETED
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.deletion import (
    PLACED_STATUSES,
    prune_empty_parents,
    remove_path,
)
from medialab_orchestrator.services.media_files import (
    PathKey,
    covers,
    fold,
    is_video,
    leads_outside,
    listing,
    media_root,
    other_videos,
    path_key,
    removal_targets,
    within_any,
)
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob, WatchlistStore
from medialab_orchestrator.store.attention import DoneWithStore

_PATH_SEPARATORS = re.compile(r"[\\/]+")
NOTHING_SELECTED = "Jellyfin has no files for this."
NOT_IN_MEDIA_FOLDER = "These files are not in medialab's media folder, so it cannot delete them."
SIZE_DIFFERS = (
    "The files do not match what Jellyfin shows. Scan the library in Jellyfin, then try again."
)
FILES_UNREADABLE = "Its files could not be read. Try again in a moment."
HOST_FOLDER_UNKNOWN = "MEDIA_HOST_DIR is not set, so medialab cannot tell which files these are."
LINK_LEADS_OUTSIDE = "This is a link to somewhere else, so medialab will not delete it."
CONTAINS_ANOTHER = "Another title in Jellyfin is inside this one, so medialab cannot delete it."
SHARED_WITH = "Another title in Jellyfin uses the same file: {title}."
PLAN_CHANGED = "The files changed since you looked. Check the list again."


@dataclass(frozen=True)
class _Plan:
    view: LibraryDeletionPlan
    title: LibraryTitle
    root: Path
    targets: list[Path] = field(default_factory=list)
    videos: set[Path] = field(default_factory=set)
    episodes: list[tuple[int, int]] = field(default_factory=list)
    jobs: list[PipelineJob] = field(default_factory=list)
    torrents: list[str] = field(default_factory=list)


def host_parts(host_path: str, media_type: MediaType) -> tuple[str, ...] | None:
    """A host path below the media type's folder, or None when it is not there."""
    base = [p for p in _PATH_SEPARATORS.split(config.media_host_dir or "") if p]
    parts = [p for p in _PATH_SEPARATORS.split(host_path) if p]
    base.append(MEDIA_TYPE_SUBDIRS[media_type])
    below = parts[len(base) :]
    if not below or ".." in parts or path_key(parts[: len(base)]) != path_key(base):
        return None
    return tuple(below)


def local_path(host_path: str, media_type: MediaType) -> Path | None:
    """The same file or folder through the media mount, if it is there."""
    below = host_parts(host_path, media_type)
    if below is None:
        return None
    path = media_root(media_type)
    for part in below:
        exact = path / part
        found = exact if exact.exists() else _spelled_differently(path, part)
        if found is None:
            return None
        path = found
    return path


def _spelled_differently(folder: Path, name: str) -> Path | None:
    """The one entry whose name differs only in case or Unicode form."""
    if not folder.is_dir():
        return None
    matches = [entry for entry in folder.iterdir() if fold(entry.name) == fold(name)]
    return matches[0] if len(matches) == 1 else None


def _selected(files: list[LibraryFile], selection: LibrarySelection) -> list[LibraryFile]:
    if selection.path is not None:
        files = [f for f in files if f.path == selection.path]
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
    if folder is None or not folder.is_dir() or other_videos(folder, set()):
        return []
    return [LibraryFile(path=title.path)]


def is_gone(host_path: str, media_type: MediaType) -> bool:
    """Known to be missing: it belongs in the media folder, which is there, and
    is not. An empty media folder more likely means the drive is away."""
    root = media_root(media_type)
    return (
        host_parts(host_path, media_type) is not None
        and root.is_dir()
        and any(root.iterdir())
        and local_path(host_path, media_type) is None
    )


def _episode_numbers(file: LibraryFile) -> range:
    if file.episode is None:
        return range(0)
    return range(file.episode, max(file.episode, file.episode_end or 0) + 1)


def _episode_keys(files: list[LibraryFile]) -> list[tuple[int, int]]:
    return [(f.season, e) for f in files if f.season is not None for e in _episode_numbers(f)]


def _episodes_going(
    files: list[LibraryFile], goes: Callable[[LibraryFile], bool]
) -> list[tuple[int, int]]:
    """The episodes of the files that go, except those another version stays for."""
    staying = set(_episode_keys([f for f in files if not goes(f)]))
    return [e for e in _episode_keys([f for f in files if goes(f)]) if e not in staying]


def _placed_paths(job: PipelineJob) -> list[Path]:
    """A movie from before placed files were recorded has only its folder."""
    if not job.files_known and job.media_type is MediaType.MOVIE and job.dest_path:
        return [Path(job.dest_path)]
    return [Path(path) for path in job.placed_paths]


def _title_paths(title: LibraryTitle) -> list[str]:
    return title.paths or [title.path]


async def titles_still_there(titles: list[LibraryTitle]) -> list[LibraryTitle]:
    """Without those whose files are all gone, which Jellyfin lists for a while."""

    def look() -> list[LibraryTitle]:
        return [
            t for t in titles if not all(is_gone(path, t.media_type) for path in _title_paths(t))
        ]

    return await asyncio.to_thread(look)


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

    async def plan(
        self, selection: LibrarySelection, *, spare_others: bool = False
    ) -> LibraryDeletionPlan:
        return (await self._build(selection, spare_others)).view

    async def files(self, item_id: str) -> LibraryFilesResponse:
        """What is left of a title, without waiting for Jellyfin to notice a deletion."""
        found = await self._jellyfin.library_title_files(item_id)
        return await asyncio.to_thread(self._still_there, found)

    @staticmethod
    def _still_there(found: LibraryFilesResponse) -> LibraryFilesResponse:
        media_type = found.title.media_type
        files = [f for f in found.files if not is_gone(f.path, media_type)]
        update: dict[str, object] = {
            "size_bytes": sum({f.path: f.size_bytes for f in files}.values())
        }
        if media_type is MediaType.SHOW:
            update["episode_count"] = len(files)
        return LibraryFilesResponse(title=found.title.model_copy(update=update), files=files)

    async def plans(self, item_ids: list[str]) -> list[LibraryDeletionPlan]:
        """One plan per title, from a single listing. A title Jellyfin no longer
        has is left out."""
        listing = {f.title.item_id: f for f in (await self._jellyfin.library_files_of_all()).titles}
        titles = [found.title for found in listing.values()]
        wanted = [listing[i] for i in dict.fromkeys(item_ids) if i in listing]

        def resolve(found: LibraryFilesResponse) -> LibraryDeletionPlan:
            title = found.title
            selection = LibrarySelection(item_id=title.item_id)
            try:
                return self._resolve(selection, title, found.files, titles, False).view
            except OSError as exc:
                app_logger.warning("No deletion plan for %s: %s", title.title, exc)
                return LibraryDeletionPlan(
                    item_id=title.item_id,
                    title=title.title,
                    media_type=title.media_type,
                    refused=FILES_UNREADABLE,
                )

        return await asyncio.to_thread(lambda: [resolve(found) for found in wanted])

    async def titles_now(self) -> list[LibraryTitle]:
        """As Jellyfin has it at this moment, for what decides about files."""
        return await titles_still_there((await self._jellyfin.library_titles()).titles)

    async def _build(self, selection: LibrarySelection, spare_others: bool = False) -> _Plan:
        found = await self._jellyfin.library_title_files(selection.item_id)
        titles = (await self._jellyfin.library_titles()).titles
        return await asyncio.to_thread(
            self._resolve, selection, found.title, found.files, titles, spare_others
        )

    def _resolve(
        self,
        selection: LibrarySelection,
        title: LibraryTitle,
        files: list[LibraryFile],
        titles: list[LibraryTitle],
        spare_others: bool,
    ) -> _Plan:
        root = media_root(title.media_type)
        view = LibraryDeletionPlan(
            item_id=selection.item_id,
            season=selection.season,
            episode=selection.episode,
            path=selection.path,
            title=title.title,
            media_type=title.media_type,
            tmdb_id=title.tmdb_id,
            following=self._following(title),
        )

        def refuse(reason: str) -> _Plan:
            return _Plan(view=view.model_copy(update={"refused": reason}), title=title, root=root)

        if not config.media_host_dir:
            return refuse(HOST_FOLDER_UNKNOWN)
        chosen = _selected(files, selection)
        if not chosen and selection.season is None and selection.path is None:
            chosen = _leftover_folder(title)
        if not chosen:
            return refuse(NOTHING_SELECTED)
        # Jellyfin may still list what an earlier delete took.
        files = [f for f in files if f in chosen or not is_gone(f.path, title.media_type)]
        located = [(f, local_path(f.path, title.media_type)) for f in chosen]
        present = [(f, path) for f, path in located if path is not None]
        if not present:
            return refuse(NOT_IN_MEDIA_FOLDER)
        if any(p.is_file() and f.size_bytes not in (0, p.stat().st_size) for f, p in present):
            return refuse(SIZE_DIFFERS)

        def key(host_path: str) -> PathKey | None:
            below = host_parts(host_path, title.media_type)
            return path_key(below) if below is not None else None

        videos = list(dict.fromkeys(path for _, path in present))
        video_keys = {key(f.path) for f, _ in present}
        others = {key(p): t for t in titles if t.item_id != title.item_id for p in _title_paths(t)}
        shared = next((t for k, t in others.items() if k is not None and k in video_keys), None)
        if shared is not None:
            return refuse(SHARED_WITH.format(title=shared.title))
        # Not checked against the disk: a neighbour that cannot be found still
        # keeps its folder. What was chosen and is already gone does not.
        kept = {k for k in [*others, *(key(f.path) for f in files)] if k is not None}
        kept -= {key(f.path) for f in chosen}
        # A title this cannot place could be anywhere, so unknown videos count then.
        unplaced = any(
            t.media_type is title.media_type and host_parts(path, t.media_type) is None
            for t in titles
            for path in _title_paths(t)
        )
        targets = removal_targets(
            videos,
            root=root,
            kept=kept,
            only_known_videos=selection.season is not None
            or selection.path is not None
            or unplaced,
            spare_others=spare_others,
        )
        target_keys = [path_key(target.relative_to(root).parts) for target in targets]
        if any(covers(target, other) for target in target_keys for other in kept):
            return refuse(CONTAINS_ANOTHER)
        if any(leads_outside(target, root) for target in targets):
            return refuse(LINK_LEADS_OUTSIDE)
        names, size = listing(targets, root)
        jobs = [
            job
            for job in self._store.list_jobs()
            if job.status in PLACED_STATUSES
            and any(within_any(path, targets) for path in _placed_paths(job))
        ]
        torrents = sorted(h for job in jobs if (h := self._torrent_going(job, targets)))
        fingerprint = hashlib.sha256("\n".join([*names, str(size), *torrents]).encode()).hexdigest()
        return _Plan(
            view=view.model_copy(
                update={
                    "files": names,
                    "size_bytes": size,
                    "torrent": bool(torrents),
                    "fingerprint": fingerprint,
                }
            ),
            title=title,
            root=root,
            targets=targets,
            videos=set(videos),
            # Jellyfin may list one file once per episode in it.
            episodes=_episodes_going(files, lambda f: key(f.path) in video_keys),
            jobs=jobs,
            torrents=torrents,
        )

    def _following(self, title: LibraryTitle) -> bool:
        if title.media_type is not MediaType.SHOW or title.tmdb_id is None:
            return False
        item = self._watchlist.get(MediaType.SHOW, title.tmdb_id)
        return item is not None and item.kind is WatchlistKind.FOLLOWING

    @staticmethod
    def _torrent_going(job: PipelineJob, targets: list[Path]) -> str | None:
        """Only once nothing of the job is left: a pack stays for its other episodes."""
        if job.torrent_hash is None or job.seeding_removed_at is not None:
            return None
        left = [p for p in _placed_paths(job) if p.exists() and not within_any(p, targets)]
        return None if left else job.torrent_hash

    async def delete(
        self, request: LibraryDeleteRequest, *, spare_others: bool = False
    ) -> LibraryDeleteResult:
        async with self._store.files_lock:
            return await self._delete(request, spare_others)

    async def _delete(
        self, request: LibraryDeleteRequest, spare_others: bool
    ) -> LibraryDeleteResult:
        plan = await self._build(request, spare_others)
        refusal = plan.view.refused
        if refusal is None and plan.view.fingerprint != request.fingerprint:
            refusal = PLAN_CHANGED
        if refusal is not None:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail=refusal,
            )
        followed = plan.title.tmdb_id if plan.view.following else None
        if followed is not None:
            # First, so the next check cannot fetch an episode while it is going.
            self._watchlist.ignore_episodes(followed, plan.episodes)
        for torrent_hash in plan.torrents:
            await self._torrent.remove_transfer(torrent_hash, delete_files=True)
        try:
            await asyncio.to_thread(self._remove, plan)
        finally:
            # Also after a failure, so that what did go is recorded.
            if plan.root.is_dir():
                await asyncio.to_thread(self._update_jobs, plan)
            await self._tell_jellyfin(plan.title)
        if followed is not None and request.stop_following:
            self._watchlist.remove(MediaType.SHOW, followed)
            # Following it again later starts over.
            for season, episode in plan.episodes:
                self._watchlist.clear_submission(followed, season, episode)
        if request.season is None and request.episode is None and request.path is None:
            DoneWithStore(self._store).drop(request.item_id)
        app_logger.info("Deleted %d library files", len(plan.view.files))
        return LibraryDeleteResult(
            title=plan.view.title,
            files_removed=len(plan.view.files),
            bytes_freed=plan.view.size_bytes,
        )

    @staticmethod
    def _remove(plan: _Plan) -> None:
        """Every target is tried. The title's own videos go last: while one
        is there Jellyfin lists it, so a failed delete can be tried again."""
        failed: list[str] = []

        def order(path: Path) -> tuple[bool, bool]:
            return path in plan.videos, is_video(path)

        for target in sorted(plan.targets, key=order):
            try:
                if target.is_dir():
                    files = [path for path in target.rglob("*") if path.is_file()]
                    for file in sorted(files, key=order):
                        file.unlink()
                remove_path(target, plan.root)
                prune_empty_parents(target, plan.root)
            except OSError as exc:
                app_logger.warning("Could not delete a library file: %s", exc.strerror)
                failed.append(target.name)
        if failed:
            raise AppException(
                status_code=fastapi_status.HTTP_500_INTERNAL_SERVER_ERROR,
                code=ErrorCode.PERMISSION_DENIED,
                detail=f"Could not delete {', '.join(failed)}; it may be playing. Try again later.",
            )

    def _update_jobs(self, plan: _Plan) -> None:
        version_left = plan.view.path is not None and not plan.episodes
        for job in plan.jobs:
            left = [path for path in _placed_paths(job) if path.exists()]
            if left:
                self._store.update_job(job.id, placed_paths=[str(path) for path in left])
                continue
            self._store.update_job(
                job.id,
                status=JobStatus.DELETED,
                last_error=None,
                deleted_at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
            if not version_left:
                self._watchlist.ignore_submission_for_job(job.id)

    async def _tell_jellyfin(self, title: LibraryTitle) -> None:
        """The files are gone either way; Jellyfin's own scan catches up if this fails."""
        try:
            await self._jellyfin.scan(path=title.path, update_type=SCAN_UPDATE_DELETED)
        except AppException as exc:
            app_logger.warning("Jellyfin was not told about a deletion: %s", exc.detail)

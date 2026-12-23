"""Find and remove what belongs to nothing anymore: folders without a video, files
from torrent sites, samples, forgotten downloads and dead torrents.

Only what the rules here know is suggested. Anything else is listed as uncertain,
and what a job, a torrent or a rename still needs is not listed at all. Removing
finds everything again and deletes exactly the files that were shown.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import status as fastapi_status
from medialab_contracts import (
    Leftover,
    LeftoverKind,
    LeftoversRemoveRequest,
    LeftoversRemoveResult,
    LeftoversResponse,
    MediaType,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.deletion import (
    SCAN_UPDATE_DELETED,
    SETTLED_STATUSES,
    prune_empty_parents,
)
from medialab_orchestrator.services.media_files import (
    COMPANION_EXTENSIONS,
    PREVIEW_IMAGES_SUFFIX,
    companions,
    fold,
    is_video,
    leads_outside,
    media_root,
)
from medialab_orchestrator.services.rename import (
    AUDIO_EXTENSIONS,
    is_unfinished,
    load_plan,
    staging_root,
    usable_root_name,
)
from medialab_orchestrator.services.tidy import TidyService
from medialab_orchestrator.store import JobStore, PipelineJob

RECENT_SECONDS = 3600
"""Something changed this lately may still be on its way."""
SAMPLE_SHARE = 0.1
"""A sample is smaller than this part of the title's largest video."""
TEXT_LIMIT_BYTES = 20_000
"""A longer text file is more likely a subtitle than an advertisement."""

TEXT_EXTENSIONS = frozenset({".txt", ".url", ".htm", ".html"})
PROGRAM_EXTENSIONS = frozenset({".exe", ".scr", ".bat", ".cmd", ".msi", ".lnk"})
_CHECKSUM_EXTENSIONS = frozenset({".sfv", ".md5", ".srr"})
_WORTHLESS_ALONE = (
    (COMPANION_EXTENSIONS - AUDIO_EXTENSIONS)
    | TEXT_EXTENSIONS
    | PROGRAM_EXTENSIONS
    | _CHECKSUM_EXTENSIONS
)
"""Of no use without a video. Music is."""
_SUBTITLE_FOLDERS = frozenset({"sub", "subs", "subtitles"})
_SAMPLE = "sample"
_SAMPLE_ENDINGS = tuple(separator + _SAMPLE for separator in "-._")
_SYSTEM_PREFIXES = (".", "@", "#", "$")
_PARTIAL_SUFFIX = ".!qb"
_STILL_WORKING = frozenset(
    {
        *("allocating", "downloading", "metadl", "forceddl", "forcedmetadl", "stalleddl"),
        *("queueddl", "checkingdl", "checkingup", "checkingresumedata", "moving"),
    }
)
"""qBittorrent states, lower case, of a torrent it is not done with."""

EMPTY_FOLDER = "This folder is empty."
NO_VIDEO = "No video in this folder, only pictures, subtitles or information files."
NO_VIDEO_OTHER_FILES = "No video in this folder, but it holds files medialab does not know."
ONLY_SAMPLE = "The only video in this folder is named as a sample."
TEXT = "Text or link files that belong to no video."
SAMPLE = "A short sample next to the full video."
PROGRAM = "A program or shortcut. No video needs one."
IN_LIBRARY = "The library has its own copy of every video in this download."
ONLY_COPY = "The library has no copy of this. It may be the only one."
DOWNLOAD_NO_VIDEO = "A download without a video."
DOWNLOAD_OTHER_FILES = "A download that also holds files medialab does not know."
TORRENT_OVER = "Its download is over. Only the entry in qBittorrent goes; files stay."
TORRENT_UNKNOWN = "medialab did not add it. Only the entry in qBittorrent goes; files stay."

TIDY_BUSY = "Tidy names is still working on the library. Finish or undo that first."
NO_MEDIA = "The media folder is empty or missing. Is its drive connected?"
CHANGED = "{count} changed since you looked, so nothing was done with them."
NOT_DELETED = "{name}: {count} files could not be deleted. They may be in use."


@dataclass(frozen=True)
class _Found:
    view: Leftover
    root: Path | None = None
    files: list[Path] = field(default_factory=list)
    folder: Path | None = None
    """Goes as well, once it is empty."""
    torrent_hash: str | None = None


@dataclass(frozen=True)
class _Contents:
    folder: Path
    files: list[Path]
    folders: list[Path]
    has_links: bool

    @property
    def videos(self) -> list[Path]:
        return [path for path in self.files if _is_video(path)]


@dataclass(frozen=True)
class _InUse:
    """What jobs and torrents still need."""

    paths: list[Path]

    def __call__(self, path: Path) -> bool:
        path = _finished_name(path)
        return any(
            path == used or used in path.parents or path in used.parents for used in self.paths
        )


def _finished_name(path: Path) -> Path:
    """qBittorrent marks a file it is still writing, but reports it without the mark."""
    return path.with_suffix("") if path.suffix.lower() == _PARTIAL_SUFFIX else path


def _is_video(path: Path) -> bool:
    return is_video(_finished_name(path))


def _contents(folder: Path) -> _Contents:
    """Raises when a part cannot be read: it could hold the video."""

    def unreadable(error: OSError) -> None:
        raise error

    files, folders, has_links = [], [folder], False
    for parent, below, names in os.walk(folder, onerror=unreadable):
        for name in below:
            path = Path(parent, name)
            has_links |= path.is_symlink()
            folders.append(path)
        for name in names:
            path = Path(parent, name)
            if path.is_symlink():
                has_links = True
            else:
                files.append(path)
    return _Contents(folder, files, folders, has_links)


def _title_folders(root: Path) -> Iterator[_Contents]:
    if not root.is_dir():
        return
    for folder in sorted(root.iterdir()):
        if (
            not folder.is_dir()
            or folder.name.startswith(_SYSTEM_PREFIXES)
            or leads_outside(folder, root)
        ):
            continue
        try:
            yield _contents(folder)
        except OSError as error:
            app_logger.info("Leftovers passes over a folder: %s", error.strerror)


def _is_recent(paths: Iterable[Path]) -> bool:
    newest = max((path.stat().st_mtime for path in paths), default=0.0)
    return newest > time.time() - RECENT_SECONDS


def _size(paths: Iterable[Path]) -> int:
    return sum(path.stat().st_size for path in paths)


def _names(files: Iterable[Path]) -> list[str]:
    """Relative to the media folder, with a folder of preview images as one."""
    base = Path(config.media_mount_path)
    names = set()
    for file in files:
        shown = next((p for p in file.parents if p.suffix == PREVIEW_IMAGES_SUFFIX), file)
        names.add(shown.relative_to(base).as_posix())
    return sorted(names)


def _fingerprint(kind: LeftoverKind, name: str, parts: Iterable[str]) -> str:
    return hashlib.sha256("\n".join([kind.value, name, *parts]).encode()).hexdigest()


def _found(
    kind: LeftoverKind,
    owner: Path,
    root: Path,
    files: list[Path],
    reason: str,
    *,
    suggested: bool = True,
    whole: bool = False,
) -> _Found:
    files = sorted(files)
    parts = [reason]
    for file in files:
        stat = file.stat()
        parts.append(f"{file.relative_to(root).as_posix()}|{stat.st_size}|{stat.st_mtime_ns}")
    # The media type's folder keeps two titles of one name apart.
    name = owner.relative_to(Path(config.media_mount_path)).as_posix()
    view = Leftover(
        kind=kind,
        name=owner.name,
        reason=reason,
        files=_names(files),
        size_bytes=_size(files),
        suggested=suggested,
        fingerprint=_fingerprint(kind, name, parts),
    )
    return _Found(view=view, root=root, files=files, folder=owner if whole else None)


def _is_named_sample(video: Path) -> bool:
    stem = fold(video.stem)
    return stem == _SAMPLE or stem.endswith(_SAMPLE_ENDINGS)


def _samples(videos: list[Path]) -> list[Path]:
    largest = max((video.stat().st_size for video in videos), default=0)
    return [
        video
        for video in videos
        if _is_named_sample(video) and video.stat().st_size < largest * SAMPLE_SHARE
    ]


def _is_stray_text(file: Path, title: Path, videos: list[Path]) -> bool:
    folders = file.relative_to(title).parts[:-1]
    return (
        file.suffix.lower() in TEXT_EXTENSIONS
        and file.stat().st_size <= TEXT_LIMIT_BYTES
        and not any(fold(folder) in _SUBTITLE_FOLDERS for folder in folders)
        and not any(fold(file.name).startswith(fold(video.stem)) for video in videos)
    )


def _with_companions(videos: list[Path]) -> list[Path]:
    files = []
    for video in videos:
        files.append(video)
        for entry in companions(video, set(videos)):
            files += [p for p in entry.rglob("*") if p.is_file()] if entry.is_dir() else [entry]
    return files


def _in_title(contents: _Contents, root: Path) -> Iterator[_Found]:
    """What is left over within one title's folder of the library."""
    folder, files, videos = contents.folder, contents.files, contents.videos
    if any(is_unfinished(file) for file in files):
        return
    if all(_is_named_sample(video) for video in videos):
        if contents.has_links or _is_recent([*files, *contents.folders]):
            return
        known = all(file.suffix.lower() in _WORTHLESS_ALONE for file in files)
        if videos:
            reason = ONLY_SAMPLE
        elif files:
            reason = NO_VIDEO if known else NO_VIDEO_OTHER_FILES
        else:
            reason = EMPTY_FOLDER
        yield _found(LeftoverKind.FOLDER, folder, root, files, reason, suggested=known, whole=True)
        return
    samples = _with_companions(_samples(videos))
    groups = (
        (LeftoverKind.SAMPLE, SAMPLE, samples),
        (
            LeftoverKind.TEXT,
            TEXT,
            [f for f in files if f not in samples and _is_stray_text(f, folder, videos)],
        ),
        (
            LeftoverKind.PROGRAM,
            PROGRAM,
            [f for f in files if f.suffix.lower() in PROGRAM_EXTENSIONS],
        ),
    )
    for kind, reason, group in groups:
        if group and not _is_recent(group):
            yield _found(kind, folder, root, group, reason)


def _in_staging(contents: _Contents, root: Path, library_sizes: set[int]) -> _Found | None:
    files, videos = contents.files, contents.videos
    if contents.has_links or _is_recent([*files, *contents.folders]):
        return None
    samples = _samples(videos)
    needed = [video for video in videos if video not in samples]
    known = all(file.suffix.lower() in _WORTHLESS_ALONE or file in videos for file in files)
    # The size, not the title: the same title can be another version.
    copied = all(video.stat().st_size in library_sizes for video in needed)
    if not copied:
        reason = ONLY_COPY
    elif not known:
        reason = DOWNLOAD_OTHER_FILES
    else:
        reason = IN_LIBRARY if needed else DOWNLOAD_NO_VIDEO
    return _found(
        LeftoverKind.DOWNLOAD,
        contents.folder,
        root,
        files,
        reason,
        suggested=copied and known,
        whole=contents.folder.is_dir(),
    )


def _downloads(root: Path) -> Iterator[_Contents]:
    yield from _title_folders(root)
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if path.name.startswith(_SYSTEM_PREFIXES) or path.is_symlink():
                continue
            if path.is_file():
                yield _Contents(path, [path], [], has_links=False)


def _job_paths(job: PipelineJob) -> Iterator[Path]:
    root = media_root(job.media_type)
    for name in (usable_root_name(job.source_path), usable_root_name(job.release_name)):
        if name:
            yield staging_root(root) / name
    if job.dest_path:
        yield Path(job.dest_path)
    yield from (Path(path) for path in job.placed_paths)
    if job.rename_plan:
        yield from (dest for _, dest in load_plan(job.rename_plan).moves)


def _changed_recently(job: PipelineJob) -> bool:
    changed = datetime.fromisoformat(job.updated_at)
    return changed > datetime.now(UTC) - timedelta(seconds=RECENT_SECONDS)


def _torrents(transfers: list[dict[str, Any]], jobs: list[PipelineJob]) -> Iterator[_Found]:
    by_hash = {job.deleted_hash: job for job in jobs if job.deleted_hash}
    by_hash |= {job.torrent_hash: job for job in jobs if job.torrent_hash}
    for transfer in transfers:
        torrent_hash = str(transfer["hash"]).lower()
        job = by_hash.get(torrent_hash)
        state = str(transfer["state"]).lower()
        if state in _STILL_WORKING:
            continue
        if job and (job.status not in SETTLED_STATUSES or _changed_recently(job)):
            continue
        reason = TORRENT_OVER if job else TORRENT_UNKNOWN
        view = Leftover(
            kind=LeftoverKind.TORRENT,
            name=str(transfer["name"]),
            reason=reason,
            suggested=job is not None,
            fingerprint=_fingerprint(LeftoverKind.TORRENT, torrent_hash, [reason]),
        )
        yield _Found(view=view, torrent_hash=torrent_hash)


def _refuse(detail: str) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT,
        code=ErrorCode.INVALID_INPUT,
        detail=detail,
    )


class LeftoversService:
    def __init__(
        self,
        *,
        jobs: JobStore,
        torrent_client: TorrentDownloaderClient,
        jellyfin_client: JellyfinClient,
        tidy: TidyService,
    ) -> None:
        self._jobs = jobs
        self._torrent = torrent_client
        self._jellyfin = jellyfin_client
        self._tidy = tidy

    async def look(self) -> LeftoversResponse:
        return LeftoversResponse(leftovers=[found.view for found in await self._find()])

    async def _find(self) -> list[_Found]:
        if self._tidy.is_halfway:
            raise _refuse(TIDY_BUSY)
        # Without this list nothing could be told to be free, so it has to answer.
        transfers = (await self._torrent.transfers())["data"]
        return await asyncio.to_thread(self._look, transfers, self._jobs.list_jobs())

    @staticmethod
    def _look(transfers: list[dict[str, Any]], jobs: list[PipelineJob]) -> list[_Found]:
        roots = [media_root(media_type) for media_type in MediaType]
        if not any(root.is_dir() and any(root.iterdir()) for root in roots):
            raise _refuse(NO_MEDIA)
        open_jobs = [job for job in jobs if job.status not in SETTLED_STATUSES]
        in_use = _InUse(
            [
                *(path for job in open_jobs for path in _job_paths(job)),
                *(Path(t["content_path"]) for t in transfers if t.get("content_path")),
            ]
        )
        found: list[_Found] = []
        sizes: set[int] = set()
        for root in roots:
            for contents in _title_folders(root):
                sizes.update(video.stat().st_size for video in contents.videos)
                if not in_use(contents.folder):
                    found += _in_title(contents, root)
        sizes.discard(0)
        for root in map(staging_root, roots):
            for contents in _downloads(root):
                if not in_use(contents.folder) and (item := _in_staging(contents, root, sizes)):
                    found.append(item)
        return [*found, *_torrents(transfers, jobs)]

    async def remove(self, request: LeftoversRemoveRequest) -> LeftoversRemoveResult:
        async with self._jobs.files_lock:
            return await self._remove(set(request.fingerprints))

    async def _remove(self, chosen: set[str]) -> LeftoversRemoveResult:
        found = [item for item in await self._find() if item.view.fingerprint in chosen]
        removed = freed = 0
        problems = []
        if changed := len(chosen) - len(found):
            problems.append(CHANGED.format(count=changed))
        for item in found:
            if item.torrent_hash is not None:
                try:
                    await self._torrent.remove_transfer(item.torrent_hash)
                except AppException as error:
                    problems.append(f"{item.view.name}: {error.detail}")
                    continue
            else:
                size, failed = await asyncio.to_thread(_delete, item)
                freed += size
                await self._tell_jellyfin(item)
                if failed:
                    problems.append(NOT_DELETED.format(name=item.view.name, count=failed))
                    continue
            removed += 1
        app_logger.info("Removed %d leftovers, %d bytes", removed, freed)
        return LeftoversRemoveResult(removed=removed, bytes_freed=freed, problems=problems)

    async def _tell_jellyfin(self, item: _Found) -> None:
        """Only about a title's folder: it lists nothing else that goes here."""
        if item.view.kind is not LeftoverKind.FOLDER:
            return
        try:
            await self._jellyfin.scan(path=str(item.folder), update_type=SCAN_UPDATE_DELETED)
        except AppException as error:
            app_logger.warning("Jellyfin was not told about a leftover: %s", error.detail)


def _delete(item: _Found) -> tuple[int, int]:
    """The listed files, then the folders that are empty after it. A file that
    came since keeps its folder. Returns the bytes freed and how many failed."""
    assert item.root is not None
    freed = failed = 0
    for file in item.files:
        try:
            size = file.stat().st_size
            file.unlink()
            freed += size
        except OSError as error:
            app_logger.warning("Could not delete a leftover: %s", error.strerror)
            failed += 1
    try:
        for file in item.files:
            prune_empty_parents(file, item.root)
        if item.folder is not None and item.folder.is_dir():
            for parent, _, _ in os.walk(item.folder, topdown=False):
                if not any(Path(parent).iterdir()):
                    Path(parent).rmdir()
    except OSError as error:
        app_logger.warning("Could not remove an emptied folder: %s", error.strerror)
        failed += 1
    return freed, failed

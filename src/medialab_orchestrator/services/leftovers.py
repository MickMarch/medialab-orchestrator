"""Find and remove what belongs to nothing anymore: folders without a video, files
from torrent sites, samples, forgotten downloads and dead torrents.

Only what the rules here know is suggested. Anything else is listed as uncertain,
and what a job, a torrent or a rename still needs is not listed at all. Removing
finds everything again and deletes exactly the files that were shown.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import re
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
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
from medialab_orchestrator.clients.jellyfin import SCAN_UPDATE_DELETED
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.deletion import (
    SETTLED_STATUSES,
    prune_empty_parents,
)
from medialab_orchestrator.services.media_files import (
    PREVIEW_IMAGES_SUFFIX,
    PROGRAM_EXTENSIONS,
    TEXT_EXTENSIONS,
    WORTHLESS_ALONE,
    Contents,
    companions,
    contents_of,
    fold,
    is_video,
    leads_outside,
    media_root,
    path_key,
)
from medialab_orchestrator.services.rename import (
    is_unfinished,
    load_plan,
    staging_root,
    usable_root_name,
)
from medialab_orchestrator.services.tidy import TidyService
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob

RECENT_SECONDS = 3600
"""Something changed this lately may still be on its way."""
SAMPLE_SHARE = 0.1
"""A sample is smaller than this part of the title's largest video."""
TEXT_LIMIT_BYTES = 20_000
"""A longer text file is more likely a subtitle than an advertisement."""

_SUBTITLE_FOLDERS = frozenset({"sub", "subs", "subtitles"})
_SAMPLE = "sample"
_SAMPLE_ENDINGS = tuple(separator + _SAMPLE for separator in "-._")
_EPISODE_CODE = re.compile(r"(?i)s\d{1,2}[ ._-]?e\d{1,3}|\b\d{1,2}x\d{2,3}\b")
_YEAR_AND_REST = re.compile(r"[ .]*[\[(].*$")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_FOLDER_YEAR = re.compile(r"\(((?:19|20)\d{2})\)")
_NOT_A_WORD = re.compile(r"[\W_]+")
_SYSTEM_PREFIXES = (".", "@", "#", "$")
_PARTIAL_SUFFIX = ".!qb"
_STILL_WORKING = frozenset(
    {
        *("allocating", "downloading", "metadl", "forceddl", "forcedmetadl", "stalleddl"),
        *("queueddl", "checkingdl", "checkingup", "checkingresumedata", "moving"),
    }
)
"""qBittorrent states, lower case, of a torrent it is not done with."""
_COMPLETE_ENDING = "up"
_COMPLETE = "uploading"
"""qBittorrent names every state of a complete torrent this way."""

EMPTY_FOLDER = "This folder is empty."
NO_VIDEO = "No video in this folder, only pictures, subtitles or information files."
NO_VIDEO_OTHER_FILES = "No video in this folder, but it holds files medialab does not know."
ONLY_SAMPLE = "The only video in this folder is named as a sample."
TEXT = "Text or link files that belong to no video."
SAMPLE = "A short sample next to the full video."
SAMPLE_OR_EPISODE = "Named as a sample, but also as an episode. Look before you delete it."
PROGRAM = "A program or shortcut. No video needs one."
IN_LIBRARY = "The library has its own copy of every video in this download."
ONLY_COPY = "medialab found no copy of this in the library. It may be the only one."
DOWNLOAD_NO_VIDEO = "A download without a video."
DOWNLOAD_OTHER_FILES = "A download that also holds files medialab does not know."
TORRENT_OVER = "Its download is over. Only the entry in qBittorrent goes; files stay."
TORRENT_INCOMPLETE = "It never finished, but its job was dismissed. Only the entry goes."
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
class _InUse:
    """What jobs and torrents still need."""

    paths: list[Path]

    def __call__(self, path: Path) -> bool:
        """The same path, or either inside the other. The host ignores case."""
        own = path_key(_finished_name(path).parts)
        used = [path_key(other.parts) for other in self.paths]
        return any(own[: len(other)] == other[: len(own)] for other in used)


def _finished_name(path: Path) -> Path:
    """qBittorrent marks a file it is still writing, but reports it without the mark."""
    return path.with_suffix("") if path.suffix.lower() == _PARTIAL_SUFFIX else path


def _is_video(path: Path) -> bool:
    return is_video(_finished_name(path))


def _title_folders(root: Path) -> Iterator[Contents]:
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
            yield contents_of(folder)
        except OSError as error:
            app_logger.info("Leftovers passes over a folder: %s", error.strerror)


@contextmanager
def _passing_over_changes() -> Iterator[None]:
    """What changes while it is looked at is not left over."""
    try:
        yield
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


def _videos(files: list[Path]) -> list[Path]:
    return [path for path in files if _is_video(path)]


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
        and file.stat().st_size < TEXT_LIMIT_BYTES
        and not any(fold(folder) in _SUBTITLE_FOLDERS for folder in folders)
        and not any(fold(file.name).startswith(fold(video.stem)) for video in videos)
    )


def _with_companions(videos: list[Path], files: list[Path]) -> list[Path]:
    going = {*videos, *(entry for video in videos for entry in companions(video, set(videos)))}
    return [file for file in files if not going.isdisjoint([file, *file.parents])]


def _in_title(contents: Contents, root: Path) -> Iterator[_Found]:
    """What is left over within one title's folder of the library."""
    folder, files, videos = contents.folder, contents.files, _videos(contents.files)
    if contents.has_links or any(is_unfinished(file) for file in files):
        return
    if all(_is_named_sample(video) for video in videos):
        if _is_recent([*files, *contents.folders]):
            return
        known = all(file.suffix.lower() in WORTHLESS_ALONE for file in files)
        if videos:
            reason = ONLY_SAMPLE
        elif files:
            reason = NO_VIDEO if known else NO_VIDEO_OTHER_FILES
        else:
            reason = EMPTY_FOLDER
        yield _found(LeftoverKind.FOLDER, folder, root, files, reason, suggested=known, whole=True)
        return
    named = _samples(videos)
    sure = [video for video in named if not _EPISODE_CODE.search(video.stem)]
    samples = _with_companions(named, files)
    groups = (
        (LeftoverKind.SAMPLE, SAMPLE, _with_companions(sure, files)),
        (
            LeftoverKind.SAMPLE,
            SAMPLE_OR_EPISODE,
            _with_companions([video for video in named if video not in sure], files),
        ),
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
            suggested = reason != SAMPLE_OR_EPISODE
            yield _found(kind, folder, root, group, reason, suggested=suggested)


def _in_staging(contents: Contents, root: Path, library_sizes: set[int]) -> _Found | None:
    files, videos = contents.files, _videos(contents.files)
    if contents.has_links or _is_recent([*files, *contents.folders]):
        return None
    samples = _samples(videos)
    needed = [v for v in videos if v not in samples or _EPISODE_CODE.search(v.stem)]
    known = all(file.suffix.lower() in WORTHLESS_ALONE or file in videos for file in files)
    # The size as well as the title: the same title can be another version.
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


def _downloads(root: Path) -> Iterator[Contents]:
    yield from _title_folders(root)
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if path.name.startswith(_SYSTEM_PREFIXES) or path.is_symlink():
                continue
            if path.is_file():
                yield Contents(path, [path], [], has_links=False)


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
        complete = state == _COMPLETE or state.endswith(_COMPLETE_ENDING)
        reason = TORRENT_OVER if job else TORRENT_UNKNOWN
        if job and job.status is JobStatus.DISMISSED and not complete:
            reason = TORRENT_INCOMPLETE
        view = Leftover(
            kind=LeftoverKind.TORRENT,
            name=str(transfer["name"]),
            reason=reason,
            suggested=reason == TORRENT_OVER,
            fingerprint=_fingerprint(LeftoverKind.TORRENT, torrent_hash, [reason]),
        )
        yield _Found(view=view, torrent_hash=torrent_hash)


def _is_named_after(download: str, folder: str) -> bool:
    """The title comes first in a release name. A year in both has to agree:
    one title can be the start of another."""
    title = _words(_YEAR_AND_REST.sub("", folder))
    if not title.strip() or not _words(download).startswith(title):
        return False
    year, years = _FOLDER_YEAR.search(folder), _YEAR.findall(download)
    return year is None or not years or year[1] in years


def _words(name: str) -> str:
    return _NOT_A_WORD.sub(" ", fold(name)).strip() + " "


class _Library:
    """The sizes of the videos that stay, by the title's folder."""

    def __init__(self, jobs: list[PipelineJob]) -> None:
        self._sizes: dict[Path, set[int]] = {}
        self._folders = [
            (name, path_key(Path(job.dest_path).parts))
            for job in jobs
            if job.dest_path
            for name in (job.source_path, job.release_name)
            if name
        ]

    def add(self, contents: Contents, going: set[Path]) -> None:
        self._sizes[contents.folder] = {
            file.stat().st_size
            for file in contents.files
            if is_video(file) and not is_unfinished(file) and file not in going
        } - {0}

    def sizes_for(self, download: str) -> set[int]:
        """Of the titles this download is named after, or was placed in."""
        placed = {folder for name, folder in self._folders if name == download}
        found: set[int] = set()
        for folder, sizes in self._sizes.items():
            if path_key(folder.parts) in placed or _is_named_after(download, folder.name):
                found |= sizes
        return found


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
        library = _Library(jobs)
        for root in roots:
            for contents in _title_folders(root):
                with _passing_over_changes():
                    here = [] if in_use(contents.folder) else list(_in_title(contents, root))
                    found += here
                    library.add(contents, {file for item in here for file in item.files})
        for root in map(staging_root, roots):
            for contents in _downloads(root):
                if in_use(contents.folder):
                    continue
                with _passing_over_changes():
                    sizes = library.sizes_for(contents.folder.name)
                    if item := _in_staging(contents, root, sizes):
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
            if leads_outside(file, item.root):
                raise OSError(errno.EXDEV, "it is a link, or behind one")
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

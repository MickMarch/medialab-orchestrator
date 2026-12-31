"""The copies of a movie that the library holds, and replacing them.

A cinema recording is only a stand-in, so a new download always replaces it;
any other copy goes only when the user said so. The old files are written on
the job when it is submitted, with size and date so that no other file that takes
the name later goes in their place, and deleted once the new ones are in the library,
through the same plan as a deletion on the Library page. What cannot go now
stays on the job for a later try.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from fastapi import status as fastapi_status
from medialab_contracts import (
    ExistingCopy,
    LibraryDeleteRequest,
    LibraryFile,
    LibrarySelection,
    MediaType,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.library import LibraryService, local_path
from medialab_orchestrator.services.media_files import is_video, media_root, path_key
from medialab_orchestrator.services.metadata import ORPHAN_TMDB_ID
from medialab_orchestrator.services.notify import Arrival
from medialab_orchestrator.services.rename import CAM_LABEL, is_certainly_cam, quality_label
from medialab_orchestrator.store import (
    JobStatus,
    JobStore,
    PipelineJob,
    ReplacedFile,
    WatchlistStore,
)

_BYTES_PER_GB = 1024**3
_CAM_SUFFIX = f" - {CAM_LABEL}"
"""How medialab names a recording, also where the title has no year."""
NOT_REPLACEABLE = (
    "The copy in the library is a disc folder, or its file was not found, so it cannot be"
    " replaced. Delete it on the Library page, or keep both."
)
ALREADY_THERE = "This movie is in the library already."
IN_LIBRARY = "This movie is in the library already: {copies}."


@dataclass(frozen=True)
class Copy:
    item_id: str
    file: LibraryFile
    is_cam: bool

    def __str__(self) -> str:
        parts = [self.file.resolution or "", f"{self.file.size_bytes / _BYTES_PER_GB:.1f} GB"]
        return " ".join(part for part in parts if part)


def is_cam_name(name: str) -> bool:
    return quality_label(MediaType.MOVIE, name) == CAM_LABEL


def _is_named_cam(stem: str) -> bool:
    """By the name of a file in the library, without its extension."""
    return stem.endswith(_CAM_SUFFIX) or is_certainly_cam(stem)


class LibraryCopies:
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
        self._library = LibraryService(
            store=store,
            watchlist=watchlist,
            torrent_client=torrent_client,
            jellyfin_client=jellyfin_client,
        )

    async def of_movie(self, tmdb_id: int) -> list[Copy]:
        """Every version in the library. Raises when Jellyfin cannot be asked:
        no answer is not the same as no copy."""
        if tmdb_id == ORPHAN_TMDB_ID:
            return []
        noted = self._noted_recordings(tmdb_id)

        def is_cam(file: LibraryFile) -> bool:
            local = local_path(file.path, MediaType.MOVIE) if noted else None
            known = noted.get(path_key(local.parts)) if local is not None else None
            if known is not None:
                return known
            # Without its extension, which may be .TS.
            stem = PureWindowsPath(file.path).stem
            return _is_named_cam(stem)

        return [
            Copy(item_id=title.item_id, file=file, is_cam=is_cam(file))
            for title in (await self._library.titles()).titles
            if title.media_type is MediaType.MOVIE and title.tmdb_id == tmdb_id
            for file in (await self._library.files(title.item_id)).files
        ]

    def _noted_recordings(self, tmdb_id: int) -> dict[tuple[str, ...], bool]:
        """Where medialab placed a recording, and whether that is still the file
        there, whatever its name says."""
        return {
            path_key(Path(path).parts): Path(path) in own
            for job in self._store.list_jobs_for_title(MediaType.MOVIE, tmdb_id)
            if job.recording
            for own in [_recordings(job)]
            for path in job.placed_paths
        }

    async def to_replace(
        self, media_type: MediaType, tmdb_id: int, existing: ExistingCopy | None
    ) -> list[ReplacedFile]:
        """The files a new download of this title replaces. Raises 409 when the
        user has to choose first. ``None`` is a client that does not ask."""
        if media_type is not MediaType.MOVIE:
            return []
        try:
            copies = await self.of_movie(tmdb_id)
        except AppException as exc:
            if existing is ExistingCopy.REPLACE:
                raise
            app_logger.warning("Library not checked for a second copy: %s", exc.detail)
            return []
        real = [copy for copy in copies if not copy.is_cam]
        if real and existing is ExistingCopy.ASK:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.COPY_IN_LIBRARY,
                detail=IN_LIBRARY.format(copies=", ".join(map(str, real))),
            )
        going = copies if existing is ExistingCopy.REPLACE else [c for c in copies if c.is_cam]
        files = self.as_replaced(going)
        if existing is ExistingCopy.REPLACE and len(files) < len(going):
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.COPY_NOT_REPLACEABLE,
                detail=NOT_REPLACEABLE,
            )
        return files

    @staticmethod
    def as_replaced(copies: list[Copy]) -> list[ReplacedFile]:
        found = (local_path(copy.file.path, MediaType.MOVIE) for copy in copies)
        return [ReplacedFile.of(path) for path in found if path is not None and path.is_file()]

    def note_finished(self, job: PipelineJob) -> PipelineJob:
        """A finished recording is noted as it was placed. Any other finished
        movie also replaces the recordings medialab placed of it, whether or not
        they were there, or listed, when it was submitted."""
        if job.media_type is not MediaType.MOVIE or job.tmdb_id == ORPHAN_TMDB_ID:
            return job
        cam_id = self._watchlist.movie_jobs(job.tmdb_id).cam_job_id
        if job.id == cam_id or is_cam_name(job.release_name):
            placed = [Path(path) for path in job.placed_paths]
            videos = [ReplacedFile.of(p) for p in placed if is_video(p) and p.is_file()]
            return self._store.update_job(job.id, recording=videos)
        known = {file.path for file in job.replaces} | set(job.placed_paths)
        found = [
            ReplacedFile.of(path)
            for other in self._store.list_jobs_for_title(MediaType.MOVIE, job.tmdb_id)
            if other.status is JobStatus.DONE
            and other.id != job.id
            and (other.id == cam_id or is_certainly_cam(other.release_name))
            for path in _recordings(other)
            if str(path) not in known
        ]
        if not found:
            return job
        return self._store.update_job(job.id, replaces=[*job.replaces, *found])

    def arrival(self, job: PipelineJob) -> Arrival:
        """What to call this movie once it is in the library, asked after
        ``note_finished`` and before it leaves the watchlist."""
        if job.media_type is not MediaType.MOVIE or job.tmdb_id == ORPHAN_TMDB_ID:
            return Arrival.PLAIN
        if job.recording or is_cam_name(job.release_name):
            item = self._watchlist.get(MediaType.MOVIE, job.tmdb_id)
            watching = (
                item is not None
                and item.movie is not None
                and not item.movie.paused
                and int(config.follow_poll_interval_seconds) > 0
            )
            return Arrival.CAM_FOR_NOW if watching else Arrival.CAM
        noted = self._noted_recordings(job.tmdb_id)
        for old in map(Path, (f.path for f in job.replaces if f.is_still_there())):
            known = noted.get(path_key(old.parts))
            if _is_named_cam(old.stem) if known is None else known:
                return Arrival.REPLACES_CAM
        return Arrival.PLAIN

    async def replace_old(self, job: PipelineJob) -> None:
        """Delete what a finished download replaces. Never raises."""
        if not job.replaces or job.status is not JobStatus.DONE:
            return
        try:
            left = await self._replace(job)
        except Exception as exc:
            app_logger.warning("Job %s: old copy not replaced yet: %s", job.id, _reason(exc))
            return
        self._store.update_job(job.id, replaces=left)

    async def _replace(self, job: PipelineJob) -> list[ReplacedFile]:
        new = [Path(path) for path in job.placed_paths]
        if not any(is_video(path) for path in new) or not all(path.is_file() for path in new):
            app_logger.warning("Job %s: its files are not there, so the old copy stays.", job.id)
            return job.replaces
        new_keys = {path_key(path.parts) for path in new}
        copies = {
            path_key(local.parts): copy
            for copy in await self.of_movie(job.tmdb_id)
            if (local := local_path(copy.file.path, job.media_type)) is not None
        }
        left = []
        for old in job.replaces:
            key = path_key(Path(old.path).parts)
            # The new file is there, so the drive is: what is missing is gone.
            if key in new_keys or not old.is_still_there():
                continue
            copy = copies.get(key)
            if copy is None or not await self._delete(job, copy, new_keys):
                left.append(old)
        return left

    async def _delete(self, job: PipelineJob, copy: Copy, new_keys: set[tuple[str, ...]]) -> bool:
        selection = LibrarySelection(item_id=copy.item_id, path=copy.file.path)
        try:
            plan = await self._library.plan(selection, spare_others=True)
            root = media_root(job.media_type)
            going = {path_key((root / name).parts) for name in plan.files}
            refusal = plan.refused or ("it includes the new one" if going & new_keys else None)
            if refusal is not None:
                app_logger.warning("Job %s: the old copy stays: %s", job.id, refusal)
                return False
            await self._library.delete(
                LibraryDeleteRequest(**selection.model_dump(), fingerprint=plan.fingerprint),
                spare_others=True,
            )
        except AppException as exc:
            app_logger.warning("Job %s: the old copy stays for now: %s", job.id, exc.detail)
            return False
        app_logger.info("Job %s: replaced the old copy.", job.id)
        return True


def _recordings(job: PipelineJob) -> list[Path]:
    """The videos the job placed that are still its own."""
    return [
        path
        for path in map(Path, job.placed_paths)
        if any(file.is_same_as(path) for file in job.recording)
    ]


def _reason(exc: Exception) -> str:
    return exc.detail if isinstance(exc, AppException) else type(exc).__name__

"""Submit a download: the one code path behind ``POST /download`` and redo.

A job is born keyed by a surrogate id; the real info-hash is not known up
front for a ``.torrent``-URL source, so it is stamped from the downloader's
response.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from fastapi import status as fastapi_status
from medialab_contracts import MediaType

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.schemas.jobs import DownloadRequest
from medialab_orchestrator.services.attention import is_held, not_submitted_message
from medialab_orchestrator.services.metadata import resolve_title_year
from medialab_orchestrator.store import (
    HashInUseError,
    JobNotFoundError,
    JobStatus,
    JobStore,
    PipelineJob,
    ReplacedFile,
    Verdict,
)

_RESPONSE_HASH_KEY = "torrent_hash"
# Keys of the downloader's bare torrent result from an automatic pick.
_PICK_NAME_KEY = "fileName"
_PICK_URL_KEY = "fileUrl"
_PICK_SIZE_KEY = "fileSize"
_MAGNET_HASH = re.compile(r"urn:btih:([0-9a-f]{40})\b", re.IGNORECASE)
_GIVEN_UP = frozenset({JobStatus.NEEDS_ATTENTION, JobStatus.DISMISSED})
_FINISHED = _GIVEN_UP | {JobStatus.DONE}
_BAD = frozenset({Verdict.WRONG, Verdict.DEAD})
ALREADY_DOWNLOADED = (
    "Medialab already has this release ({name}), so it was not downloaded again. "
    "Choose another one, or use Redo on its job."
)


WRONG_BEFORE = "This is a release that was not the right one before. Another one can be tried."
DEAD_BEFORE = "Nobody shared this release before. Another one can be tried."


def create_submitted_job(
    store: JobStore,
    payload: DownloadRequest,
    *,
    redo_of: str | None = None,
    replaces: Iterable[ReplacedFile] = (),
    added_by: str | None = None,
    size_bytes: int | None = None,
    tries: int = 0,
    is_picked: bool = False,
) -> PipelineJob:
    """The ``DOWNLOAD_SUBMITTED`` row for a download request, before any
    downstream call. Completion overwrites ``release_name`` with the on-disk name.
    ``is_picked`` says that medialab chose the release, and not a person."""
    return store.create_job(
        release_name=payload.release_name.strip(),
        media_type=payload.media_type,
        tmdb_id=payload.tmdb_id,
        season=payload.season,
        episode=payload.episode,
        redo_of=redo_of,
        replaces=replaces,
        added_by=added_by,
        size_bytes=size_bytes,
        tries=tries,
        picked_name=payload.release_name.strip() if is_picked else None,
    )


def marks_of(jobs: Iterable[PipelineJob]) -> list[str]:
    """The hashes and names a pick leaves these releases out by. The name on disk
    comes last, since it seldom is the one a search finds."""
    jobs = list(jobs)
    marks = [m for job in jobs for m in (job.torrent_hash or job.deleted_hash, job.picked_name)]
    marks += [job.release_name for job in jobs]
    return list(dict.fromkeys(mark for mark in marks if mark))


def bad_releases(
    store: JobStore,
    media_type: MediaType,
    tmdb_id: int,
    *,
    season: int | None = None,
    episode: int | None = None,
) -> list[str]:
    """What a pick leaves out: a person said that it is not this title, or nobody
    shared it. A release for one other episode cannot be found for this one."""
    return marks_of(
        job
        for job in store.list_jobs_for_title(media_type, tmdb_id)
        if job.verdict in _BAD
        and (
            episode is None or job.episode is None or (job.season, job.episode) == (season, episode)
        )
    )


async def submit_job(
    job: PipelineJob,
    payload: DownloadRequest,
    *,
    store: JobStore,
    torrent: TorrentDownloaderClient,
    refuse_known: bool = False,
    takes_from_gone: bool = False,
    is_wanted: Callable[[], bool] | None = None,
) -> PipelineJob:
    """Resolve the title best effort, forward the download, stamp the hash.

    The tmdb_id is known at submit, so ``/jobs`` shows "Title (Year)" from the
    start; a metadata hiccup must not block the download, and RESOLVE_META
    backfills it. The downloader returns the hash it resolved (parsed from a
    magnet, or read back from qBittorrent for a ``.torrent`` URL). When it is
    missing nothing backfills it: the completion webhook resolves by hash and
    orphan-inserts, and the health poll flags the hashless row after the grace
    period. A refused download flags the row and re-raises. ``refuse_known``
    also refuses a release that another job has, before it is downloaded when
    the source tells its hash; one that came to nothing gives its torrent up.
    ``takes_from_gone`` lets the job have the torrent of an earlier one of the
    title whose files are gone, for a caller that knows the title is missing.
    ``is_wanted`` is asked last, since the lookup before it takes a while.
    """
    try:
        title, year = await resolve_title_year(torrent, payload.media_type, payload.tmdb_id)
        if title:
            job = store.update_job(job.id, resolved_title=title, resolved_year=year)
    except AppException as exc:
        app_logger.warning("Title resolve at submit failed for %s: %s", job.id, exc.detail)

    if is_wanted is not None and not is_wanted():
        return store.update_job(job.id, status=JobStatus.DISMISSED)
    try:
        if refuse_known:
            _refuse_known(store, job, payload.source_url)
        result = await torrent.download(
            source_url=payload.source_url,
            media_type=payload.media_type,
            tmdb_id=payload.tmdb_id,
        )
    except Exception as exc:
        # The row exists but no torrent does: flag it so it is not left
        # DOWNLOAD_SUBMITTED forever, then let the caller see the error.
        detail = exc.detail if isinstance(exc, AppException) else str(exc)
        if store.get_job_by_id(job.id).status is not JobStatus.DELETED:  # cancelled meanwhile
            store.update_job(
                job.id, status=JobStatus.NEEDS_ATTENTION, last_error=not_submitted_message(detail)
            )
        raise
    torrent_hash = result.get(_RESPONSE_HASH_KEY) if isinstance(result, dict) else None
    if torrent_hash:
        if store.get_job_by_id(job.id).status is JobStatus.DELETED:
            # Cancelled while it was on its way to qBittorrent.
            if _owner(store, torrent_hash) is None:
                await torrent.remove_transfer(torrent_hash, delete_files=True)
            return store.get_job_by_id(job.id)
        verdict = _verdict_before(store, job, torrent_hash)
        if verdict is not None:
            why = DEAD_BEFORE if verdict is Verdict.DEAD else WRONG_BEFORE
            # It was found under another name; from now on that one is left out too.
            await torrent.remove_transfer(torrent_hash, delete_files=True)
            store.update_job(
                job.id,
                verdict=verdict,
                status=JobStatus.DISMISSED if takes_from_gone else JobStatus.NEEDS_ATTENTION,
                last_error=not_submitted_message(why),
            )
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail=why,
            )
        if refuse_known:
            _take_over(store, job, torrent_hash)
        if takes_from_gone:
            _take_from_gone(store, job, torrent_hash)
        try:
            job = store.stamp_hash(job.id, torrent_hash)
        except HashInUseError as exc:
            # qBittorrent deduplicated the add onto a torrent a live job already
            # tracks. Fail this job with the pointer instead of a 500: the
            # existing job carries the download.
            app_logger.warning("Download %s: %s", job.id, exc)
            job = store.update_job(job.id, status=JobStatus.NEEDS_ATTENTION, last_error=str(exc))
            if refuse_known:
                owner = store.get_job_by_id(exc.job_id)
                await _undo_add(torrent, owner, torrent_hash)
                raise _already_downloaded(owner) from exc
    return job


def _refuse_known(store: JobStore, job: PipelineJob, source_url: str) -> None:
    found = _MAGNET_HASH.search(source_url)
    if found is None:
        return
    owner = _owner(store, found[1])
    if owner is not None and not _gives_way(owner, job):
        raise _already_downloaded(owner)


def _owner(store: JobStore, torrent_hash: str) -> PipelineJob | None:
    try:
        return store.get_job_by_hash(torrent_hash)
    except JobNotFoundError:
        return None


def _verdict_before(store: JobStore, job: PipelineJob, torrent_hash: str) -> Verdict | None:
    """Why a release that medialab chose again was no good before."""
    if job.picked_name is None:
        return None
    owner = _owner(store, torrent_hash)
    if owner is not None and owner.status is not JobStatus.DISMISSED:
        return None
    return next(
        (
            other.verdict
            for other in store.list_jobs_for_title(job.media_type, job.tmdb_id)
            if other.verdict in _BAD
            and torrent_hash.lower() in (other.torrent_hash, other.deleted_hash)
        ),
        None,
    )


def _gives_way(owner: PipelineJob, job: PipelineJob) -> bool:
    """An earlier try at the same title that came to nothing."""
    return (
        owner.status in _GIVEN_UP
        and not owner.placed_paths
        and not is_held(owner)
        and (owner.media_type, owner.tmdb_id) == (job.media_type, job.tmdb_id)
    )


def _take_over(store: JobStore, job: PipelineJob, torrent_hash: str) -> None:
    owner = _owner(store, torrent_hash)
    if owner is not None and _gives_way(owner, job):
        store.release_hash(owner.id)
        store.update_job(owner.id, status=JobStatus.DISMISSED)


def _take_from_gone(store: JobStore, job: PipelineJob, torrent_hash: str) -> None:
    owner = _owner(store, torrent_hash)
    if (
        owner is None
        or owner.status not in _FINISHED
        or is_held(owner)
        or (owner.media_type, owner.tmdb_id) != (job.media_type, job.tmdb_id)
        or any(Path(path).exists() for path in owner.placed_paths)
    ):
        return
    store.release_hash(owner.id)
    if owner.status is JobStatus.NEEDS_ATTENTION:
        store.update_job(owner.id, status=JobStatus.DISMISSED)


async def _undo_add(
    torrent: TorrentDownloaderClient, owner: PipelineJob, torrent_hash: str
) -> None:
    """The torrent of a finished job had left qBittorrent, so it was just added."""
    if owner.status is not JobStatus.DONE or owner.seeding_removed_at is None:
        return
    try:
        await torrent.remove_transfer(torrent_hash)
    except AppException as exc:
        app_logger.warning("Torrent %s not removed again: %s", torrent_hash, exc.detail)


def _already_downloaded(owner: PipelineJob) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT,
        code=ErrorCode.ALREADY_DOWNLOADED,
        detail=ALREADY_DOWNLOADED.format(name=owner.release_name or owner.id),
    )


def pick_size(result: dict[str, Any]) -> int:
    """How large an automatic pick is."""
    return int(result.get(_PICK_SIZE_KEY) or 0)


def pick_request(
    result: dict[str, Any],
    *,
    media_type: MediaType,
    tmdb_id: int,
    season: int | None = None,
    episode: int | None = None,
) -> DownloadRequest:
    """The download request for an automatic pick, which is the downloader's
    bare torrent result."""
    return DownloadRequest(
        source_url=str(result[_PICK_URL_KEY]),
        media_type=media_type,
        tmdb_id=tmdb_id,
        release_name=str(result.get(_PICK_NAME_KEY, "")),
        season=season,
        episode=episode,
    )

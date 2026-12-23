"""Submit a download: the one code path behind ``POST /download`` and redo.

A job is born keyed by a surrogate id; the real info-hash is not known up
front for a ``.torrent``-URL source, so it is stamped from the downloader's
response.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from fastapi import status as fastapi_status
from medialab_contracts import MediaType

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.schemas.jobs import DownloadRequest
from medialab_orchestrator.services.attention import not_submitted_message
from medialab_orchestrator.services.metadata import resolve_title_year
from medialab_orchestrator.store import (
    HashInUseError,
    JobNotFoundError,
    JobStatus,
    JobStore,
    PipelineJob,
)

_RESPONSE_HASH_KEY = "torrent_hash"
# Keys of the downloader's bare torrent result from an automatic pick.
_PICK_NAME_KEY = "fileName"
_PICK_URL_KEY = "fileUrl"
_MAGNET_HASH = re.compile(r"urn:btih:([0-9a-f]{40})\b", re.IGNORECASE)
ALREADY_DOWNLOADED = (
    "Medialab already has this release ({name}), so it was not downloaded again. "
    "Choose another one, or use Redo on its job."
)


def create_submitted_job(
    store: JobStore,
    payload: DownloadRequest,
    *,
    redo_of: str | None = None,
    replaces: Iterable[str] = (),
) -> PipelineJob:
    """The ``DOWNLOAD_SUBMITTED`` row for a download request, before any
    downstream call. Completion overwrites ``release_name`` with the on-disk name."""
    return store.create_job(
        release_name=payload.release_name.strip(),
        media_type=payload.media_type,
        tmdb_id=payload.tmdb_id,
        season=payload.season,
        episode=payload.episode,
        redo_of=redo_of,
        replaces=replaces,
    )


async def submit_job(
    job: PipelineJob,
    payload: DownloadRequest,
    *,
    store: JobStore,
    torrent: TorrentDownloaderClient,
    refuse_known: bool = False,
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
    the source tells its hash.
    """
    try:
        title, year = await resolve_title_year(torrent, payload.media_type, payload.tmdb_id)
        if title:
            job = store.update_job(job.id, resolved_title=title, resolved_year=year)
    except AppException as exc:
        app_logger.warning("Title resolve at submit failed for %s: %s", job.id, exc.detail)

    try:
        if refuse_known:
            _refuse_known(store, payload.source_url)
        result = await torrent.download(
            source_url=payload.source_url,
            media_type=payload.media_type,
            tmdb_id=payload.tmdb_id,
        )
    except Exception as exc:
        # The row exists but no torrent does: flag it so it is not left
        # DOWNLOAD_SUBMITTED forever, then let the caller see the error.
        detail = exc.detail if isinstance(exc, AppException) else str(exc)
        store.update_job(
            job.id, status=JobStatus.NEEDS_ATTENTION, last_error=not_submitted_message(detail)
        )
        raise
    torrent_hash = result.get(_RESPONSE_HASH_KEY) if isinstance(result, dict) else None
    if torrent_hash:
        try:
            job = store.stamp_hash(job.id, torrent_hash)
        except HashInUseError as exc:
            # qBittorrent deduplicated the add onto a torrent a live job already
            # tracks. Fail this job with the pointer instead of a 500: the
            # existing job carries the download.
            app_logger.warning("Download %s: %s", job.id, exc)
            job = store.update_job(job.id, status=JobStatus.FAILED, last_error=str(exc))
            if refuse_known:
                raise _already_downloaded(store.get_job_by_id(exc.job_id)) from exc
    return job


def _refuse_known(store: JobStore, source_url: str) -> None:
    found = _MAGNET_HASH.search(source_url)
    if found is None:
        return
    try:
        owner = store.get_job_by_hash(found[1])
    except JobNotFoundError:
        return
    raise _already_downloaded(owner)


def _already_downloaded(owner: PipelineJob) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT,
        code=ErrorCode.ALREADY_DOWNLOADED,
        detail=ALREADY_DOWNLOADED.format(name=owner.release_name or owner.id),
    )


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

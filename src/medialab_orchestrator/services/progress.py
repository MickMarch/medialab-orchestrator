"""Live download progress on job reads, and the shared DOWNLOADING rule.

A job listing that includes an active download makes one transfers read,
joins it to the jobs by lowercase hash and attaches ``JobProgress``. The same
join applies ``advance_to_downloading``, the one forward-only rule the health
poll also uses, so the two paths cannot drift. The read is best effort: a
downstream failure returns the jobs without progress.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from medialab_contracts import ETA_UNKNOWN_SECONDS, JobProgress

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.schemas.jobs import JobView
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob

ACTIVE_DOWNLOAD_STATES = frozenset({"downloading", "stalledDL", "metaDL", "forcedDL"})
"""qBittorrent states where the torrent is started and fetching (stalled
means started but no peers right now). Queued, paused and checking are not."""

_PROGRESS_TIMEOUT_SECONDS = 5.0
"""Pages wait for this; without an answer they show no progress."""

AWAITING_DOWNLOAD = frozenset({JobStatus.DOWNLOAD_SUBMITTED, JobStatus.DOWNLOADING})
"""Job statuses still waiting on qBittorrent."""

_TRANSFERS_DATA_KEY = "data"
_HASH_KEY = "hash"
_STATE_KEY = "state"
_PROGRESS_KEY = "progress"
_SPEED_KEY = "download_speed"
_ETA_KEY = "eta_seconds"
_IDLE_KEY = "idle_seconds"
_NO_PROGRESS = 0.0
_NO_SPEED = 0
_UNKNOWN_STATE = ""


def index_transfers(payload: Any) -> dict[str, dict[str, Any]]:
    """The downloader's ``/transfers`` payload keyed by lowercase hash."""
    return {
        str(transfer[_HASH_KEY]).lower(): transfer
        for transfer in (payload or {}).get(_TRANSFERS_DATA_KEY, [])
        if transfer.get(_HASH_KEY)
    }


def advance_to_downloading(
    store: JobStore, job: PipelineJob, transfer: dict[str, Any]
) -> PipelineJob:
    """Move a ``DOWNLOAD_SUBMITTED`` job to ``DOWNLOADING`` when qBittorrent is
    actively fetching it. Forward-only and idempotent; returns the current job."""
    if (
        job.status is JobStatus.DOWNLOAD_SUBMITTED
        and transfer.get(_STATE_KEY) in ACTIVE_DOWNLOAD_STATES
    ):
        return store.update_job(job.id, status=JobStatus.DOWNLOADING)
    return job


def job_progress(transfer: dict[str, Any]) -> JobProgress:
    """Map a transfer to ``JobProgress``; qBittorrent's unknown ETA becomes None."""
    eta = transfer.get(_ETA_KEY)
    return JobProgress(
        progress=float(transfer.get(_PROGRESS_KEY, _NO_PROGRESS)),
        download_speed=int(transfer.get(_SPEED_KEY, _NO_SPEED)),
        eta_seconds=None if eta is None or int(eta) == ETA_UNKNOWN_SECONDS else int(eta),
        state=str(transfer.get(_STATE_KEY, _UNKNOWN_STATE)),
        idle_seconds=transfer.get(_IDLE_KEY),
    )


def _active_hash(job: PipelineJob, with_stuck: bool) -> str | None:
    """The lowercase hash of a job still waiting on qBittorrent, else None."""
    is_stuck = with_stuck and job.status is JobStatus.NEEDS_ATTENTION
    if (is_stuck or job.status in AWAITING_DOWNLOAD) and job.torrent_hash:
        return job.torrent_hash.lower()
    return None


async def with_progress(
    jobs: Iterable[PipelineJob],
    *,
    store: JobStore,
    torrent: TorrentDownloaderClient,
    with_stuck: bool = False,
    last: dict[str, JobProgress] | None = None,
) -> list[JobView]:
    """Job views with live progress attached to active downloads, and when asked
    for also to those that need attention.

    No active job means no downstream call. A failed transfers read is logged
    and the jobs are returned as stored. ``last`` is filled with what the stuck ones
    had and read when that happens: they stand still, and what arrived of them counts.
    """
    jobs = list(jobs)
    if not any(_active_hash(job, with_stuck) for job in jobs):
        return [JobView.from_job(job) for job in jobs]
    try:
        async with asyncio.timeout(_PROGRESS_TIMEOUT_SECONDS):
            transfers = index_transfers(await torrent.transfers())
    except (AppException, TimeoutError) as exc:
        detail = exc.detail if isinstance(exc, AppException) else "no answer in time"
        app_logger.warning("Job progress skipped: %s", detail)
        return [_with_last(job, last or {}) for job in jobs]

    views: list[JobView] = []
    for job in jobs:
        active_hash = _active_hash(job, with_stuck)
        transfer = transfers.get(active_hash) if active_hash else None
        if transfer is None:
            views.append(JobView.from_job(job))
            continue
        current = advance_to_downloading(store, job, transfer)
        view = JobView.from_job(current)
        view.progress = job_progress(transfer)
        views.append(view)
    if last is not None:
        last.clear()
        last.update({v.id: v.progress for v in views if v.progress and _is_still(v)})
    return views


def _is_still(job: PipelineJob | JobView) -> bool:
    return job.status is JobStatus.NEEDS_ATTENTION


def _with_last(job: PipelineJob, last: dict[str, JobProgress]) -> JobView:
    view = JobView.from_job(job)
    if _is_still(job):
        view.progress = last.get(job.id)
    return view

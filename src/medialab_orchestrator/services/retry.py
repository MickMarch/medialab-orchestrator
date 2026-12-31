"""Try a job again, for a person: go on with a download that stopped, or run the steps
after it again."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import status as fastapi_status
from medialab_contracts import AttentionCause

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services.attention import (
    TORRENT_GONE_MESSAGE,
    attention_cause,
    is_held,
)
from medialab_orchestrator.services.health_poll import is_complete
from medialab_orchestrator.services.progress import AWAITING_DOWNLOAD, index_transfers
from medialab_orchestrator.services.worker import PipelineWorker
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob

KEEP_WAITING_FOR = timedelta(days=7)
"""How long a download that nobody shares goes on before somebody is asked again."""

CLOSED_STATUSES = frozenset({JobStatus.DELETED, JobStatus.DISMISSED})


def _refused(code: ErrorCode, detail: str) -> AppException:
    return AppException(status_code=fastapi_status.HTTP_409_CONFLICT, code=code, detail=detail)


def is_kept_waiting(job: PipelineJob) -> bool:
    return job.wait_until is not None and datetime.fromisoformat(job.wait_until) > datetime.now(UTC)


async def retry_job(
    job: PipelineJob, *, store: JobStore, torrent: TorrentDownloaderClient, worker: PipelineWorker
) -> PipelineJob:
    """The automatic budgets start over. The job can come back failed again."""
    if job.status in CLOSED_STATUSES:
        raise _refused(
            ErrorCode.JOB_NOT_RETRYABLE,
            f"Job {job.id} is {job.status.value}; a closed job cannot be retried.",
        )
    if job.torrent_hash is None:
        # The pipeline needs the info-hash (transfer_info, stop-seeding). A job
        # whose hash never got stamped cannot be advanced; the completion webhook
        # is what stamps + drives it.
        raise _refused(
            ErrorCode.INVALID_INPUT, f"Job {job.id} has no torrent hash yet; cannot retry."
        )
    if is_held(job):
        raise _refused(
            ErrorCode.JOB_NOT_RETRYABLE,
            "This may be another show. Say under Needs attention whether it is the right one.",
        )
    cause = attention_cause(job)
    is_unfinished = job.status in AWAITING_DOWNLOAD or cause in (
        AttentionCause.DOWNLOAD_ERROR,
        AttentionCause.NOBODY_SHARES,
        AttentionCause.TORRENT_GONE,
    )
    if is_unfinished:
        # The steps after the download would put half a file in the library.
        transfer = index_transfers(await torrent.transfers()).get(job.torrent_hash)
        if transfer is None:
            store.update_job(
                job.id, status=JobStatus.NEEDS_ATTENTION, last_error=TORRENT_GONE_MESSAGE
            )
            raise _refused(
                ErrorCode.JOB_NOT_RETRYABLE, "The download is gone. Try another copy instead."
            )
        if not is_complete(transfer):
            await torrent.resume_transfer(job.torrent_hash)
            if cause is AttentionCause.NOBODY_SHARES:
                until = (datetime.now(UTC) + KEEP_WAITING_FOR).isoformat(timespec="seconds")
                store.update_job(job.id, verdict=None, wait_until=until)
            return store.update_job(
                job.id, status=JobStatus.DOWNLOADING, last_error=None, attempts=0, remediations=0
            )
    store.update_job(job.id, attempts=0, remediations=0)
    return await worker.process(job.torrent_hash)

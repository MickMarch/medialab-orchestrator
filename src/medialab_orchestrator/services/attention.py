"""Why a job is waiting on a human, derived from the error its writer left.

The health poll and the worker encode the cause in ``last_error``; this module
owns the message shapes so the writers and the reader cannot drift. Clients
use the cause to offer the one action that can end the attention state
(``docs/specs/dismiss-attention-jobs.md``).
"""

from __future__ import annotations

from medialab_contracts import AttentionCause

from medialab_orchestrator.store import JobStatus, PipelineJob, Verdict

TORRENT_GONE_MESSAGE = "torrent no longer in qBittorrent"
"""Written by the health poll when a job's transfer vanished before completion."""
NOT_SUBMITTED_PREFIX = "download never reached qBittorrent: "
"""Written at submit when the downloader refused the download."""
NO_HASH_MESSAGE = (
    "no torrent hash recorded after submit; the torrent may have been added without one, "
    "so check the transfers before redoing it"
)
"""Written by the health poll when a job stays hashless past the grace period."""

MAY_BE_WRONG_PREFIX = "May be another show: "
"""Written by the worker when the files do not fit the show they were picked for."""

NOBODY_SHARES_MESSAGE = "nobody is sharing it"
"""Written when a download got no data for hours and nobody has a whole copy."""

_DOWNLOAD_ERROR_PREFIX = "qBittorrent state "
_STEP_SEPARATOR = ": "

ATTENTION_STATUSES = frozenset({JobStatus.NEEDS_ATTENTION, JobStatus.FAILED})
"""Statuses a human may act on: retry, redo or dismiss."""


def download_error_message(state: str, resumes: int) -> str:
    """Written by the health poll once its resume budget is spent."""
    return f"{_DOWNLOAD_ERROR_PREFIX}{state} after {resumes} resumes"


def step_error_message(step: JobStatus, detail: str) -> str:
    """Written by the worker when a pipeline step raises."""
    return f"{step.value}{_STEP_SEPARATOR}{detail}"


def not_submitted_message(detail: str) -> str:
    """A job whose download was refused or never got a torrent hash."""
    return f"{NOT_SUBMITTED_PREFIX}{detail}"


def may_be_wrong_message(why: str) -> str:
    return f"{MAY_BE_WRONG_PREFIX}{why}"


def is_held(job: PipelineJob) -> bool:
    """Whether a person has to say if it is for the right show."""
    return attention_cause(job) is AttentionCause.MAY_BE_WRONG and job.verdict is not Verdict.RIGHT


def never_started(job: PipelineJob) -> bool:
    """The download was refused before it reached qBittorrent, for example without
    the VPN. That says nothing about the copy."""
    return job.torrent_hash is None and (job.last_error or "").startswith(NOT_SUBMITTED_PREFIX)


def _step_prefix(step: JobStatus) -> str:
    return f"{step.value}{_STEP_SEPARATOR}"


def attention_cause(job: PipelineJob) -> AttentionCause | None:
    """The cause behind a flagged job, or None when it is not flagged.

    ``TORRENT_GONE`` requires that nothing was placed: with files in the
    library a redo is no longer a free replacement.
    """
    if job.status not in ATTENTION_STATUSES:
        return None
    error = job.last_error or ""
    if error == TORRENT_GONE_MESSAGE:
        return AttentionCause.TORRENT_GONE if not job.placed_paths else AttentionCause.OTHER
    if error == NOBODY_SHARES_MESSAGE:
        return AttentionCause.NOBODY_SHARES
    if error.startswith(_DOWNLOAD_ERROR_PREFIX):
        return AttentionCause.DOWNLOAD_ERROR
    if error.startswith(MAY_BE_WRONG_PREFIX):
        return AttentionCause.MAY_BE_WRONG
    if error.startswith(_step_prefix(JobStatus.RENAME)):
        return AttentionCause.RENAME
    if error.startswith(_step_prefix(JobStatus.SCAN)):
        return AttentionCause.SCAN
    return AttentionCause.OTHER

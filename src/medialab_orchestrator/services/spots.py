"""How many downloads of one show are going. See ``docs/specs/steady-downloads.md``."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services.health_poll import is_complete
from medialab_orchestrator.services.progress import AWAITING_DOWNLOAD, index_transfers
from medialab_orchestrator.store import PipelineJob

STALLED_AFTER_SECONDS = 3600
"""Without data for so long, a download holds up no other."""

WATCHED_FOR_SECONDS = 600.0
"""How long it has to be seen like that: nothing runs while the computer sleeps, and
downloads take a while to go on afterwards."""

LONGEST_STEP_SECONDS = 120.0
"""What one look adds at most; the time before it was not watched."""

_PAUSED_STATES = frozenset({"stoppedDL", "pausedDL"})
_QUEUED_STATES = frozenset({"queuedDL", "checkingDL", "checkingResumeData", "allocating", "moving"})
"""qBittorrent has not let it try yet, so no data says nothing."""

type _Transfer = dict[str, Any]


def _has_no_data(transfer: _Transfer) -> bool:
    idle = transfer.get("idle_seconds")
    return (
        transfer.get("state") not in _QUEUED_STATES
        and idle is not None
        and idle >= STALLED_AFTER_SECONDS
    )


def _is_connected(payload: Any) -> bool:
    return (payload or {}).get("is_connected") is True


def _is_new(job: PipelineJob) -> bool:
    age = datetime.now(UTC) - datetime.fromisoformat(job.created_at)
    return age.total_seconds() < float(config.unsubmitted_grace_seconds)


class Spots:
    """Which downloads hold up the next one. ``payload`` is the downloader's
    ``/transfers`` answer, or ``None`` when there was none."""

    def __init__(self) -> None:
        self._stalled: dict[str, float] = {}
        """Seconds that each job was seen without data, without a break."""
        self._last_look: float | None = None

    def look(self, jobs: Iterable[PipelineJob], payload: Any) -> None:
        now, last = monotonic(), self._last_look
        self._last_look = now
        passed = 0.0 if last is None else min(now - last, LONGEST_STEP_SECONDS)
        transfers = index_transfers(payload)
        stalled: dict[str, float] = {}
        for job in jobs:
            transfer = transfers.get((job.torrent_hash or "").lower())
            if transfer is not None and _is_connected(payload) and _has_no_data(transfer):
                stalled[job.id] = self._stalled[job.id] + passed if job.id in self._stalled else 0.0
        self._stalled = stalled

    def taken(self, jobs: Iterable[PipelineJob], payload: Any) -> int:
        """Without an answer every open download counts."""
        transfers = None if payload is None else index_transfers(payload)
        return sum(self._takes_one(job, transfers) for job in jobs)

    def _takes_one(self, job: PipelineJob, transfers: dict[str, _Transfer] | None) -> bool:
        if job.status not in AWAITING_DOWNLOAD:
            return False
        if transfers is None:
            return True
        transfer = transfers.get((job.torrent_hash or "").lower())
        if transfer is None:
            # On its way to qBittorrent, or gone from there.
            return _is_new(job)
        if is_complete(transfer) or transfer.get("state") in _PAUSED_STATES:
            return False
        return self._stalled.get(job.id, 0.0) < WATCHED_FOR_SECONDS or not _has_no_data(transfer)


def is_standstill(jobs: Iterable[PipelineJob], payload: Any) -> bool:
    """Whether nothing of a show gets data and no tracker answers. That can be the
    connection, or only that everybody who shared these is gone."""
    if payload is None or _is_connected(payload):
        return False
    transfers = index_transfers(payload)
    return all(
        (transfer := transfers.get((job.torrent_hash or "").lower())) is not None
        and _has_no_data(transfer)
        for job in jobs
        if job.status in AWAITING_DOWNLOAD
    )

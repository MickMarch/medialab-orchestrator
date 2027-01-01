"""How many downloads of one show are going. See ``docs/specs/steady-downloads.md``."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from medialab_orchestrator.services.health_poll import is_complete
from medialab_orchestrator.services.progress import AWAITING_DOWNLOAD, index_transfers
from medialab_orchestrator.store import PipelineJob

STALLED_AFTER_SECONDS = 3600
"""Without data for so long, a download holds up no other."""

_PAUSED_STATES = frozenset({"stoppedDL", "pausedDL"})
_QUEUED_STATES = frozenset({"queuedDL", "checkingDL", "checkingResumeData", "allocating", "moving"})
"""qBittorrent has not let it try yet, so no data says nothing."""


def _takes_spot(job: PipelineJob, transfers: dict[str, dict[str, Any]], is_connected: bool) -> bool:
    if job.status not in AWAITING_DOWNLOAD:
        return False
    transfer = transfers.get((job.torrent_hash or "").lower())
    if transfer is None:
        # On its way to qBittorrent, or about to be flagged as gone.
        return True
    state = transfer.get("state")
    if is_complete(transfer) or state in _PAUSED_STATES:
        return False
    idle = transfer.get("idle_seconds")
    # Without a connection everything stands still, and one more would as well.
    is_stalled = is_connected and idle is not None and idle >= STALLED_AFTER_SECONDS
    return state in _QUEUED_STATES or not is_stalled


def spots_taken(jobs: Iterable[PipelineJob], payload: Any) -> int:
    """Of the downloader's ``/transfers`` answer; without one every open download counts."""
    transfers = index_transfers(payload)
    is_connected = (payload or {}).get("is_connected") is True
    return sum(_takes_spot(job, transfers, is_connected) for job in jobs)

"""Downloads that nobody shares: another copy takes the place of one, or somebody is
asked. See ``docs/specs/dead-copies.md``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from time import monotonic
from typing import Any

from medialab_contracts import AttentionCause, MediaType, SeasonFollowMode

from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.deps import AppContext
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.another_copy import (
    NoOtherCopyError,
    OtherCopyTooLargeError,
    find_other_copy,
    take_its_place,
)
from medialab_orchestrator.services.attention import (
    NOBODY_SHARES_MESSAGE,
    TORRENT_GONE_MESSAGE,
    attention_cause,
)
from medialab_orchestrator.services.attention_items import is_fetched_by_follow
from medialab_orchestrator.services.health_poll import PAUSED_POLL_RECHECK_SECONDS, is_complete
from medialab_orchestrator.services.progress import (
    ACTIVE_DOWNLOAD_STATES,
    AWAITING_DOWNLOAD,
    index_transfers,
)
from medialab_orchestrator.services.redo import delete_stuck
from medialab_orchestrator.services.retry import is_kept_waiting
from medialab_orchestrator.store import JobStatus, PipelineJob, Verdict

SEEN_FOR_SECONDS = 3600.0
"""How long it has to look dead while medialab watches: trackers take a while to
answer after a start."""
SECONDS_PER_CHECK = 20 * 60.0
COPIES_MAX = 3
"""After so many dead copies of the same, somebody is asked."""

FAILURES_MAX = 3
"""After so many searches that broke off, somebody is asked."""

_SECONDS_PER_HOUR = 3600
_TIMES_WITH_SHARERS = 2
"""How many times as long it may have no data while a tracker lists sharers: some
of those are gone, or cannot be reached."""
_RUNNING_STATES = ACTIVE_DOWNLOAD_STATES | {"forcedMetaDL"}
_WHOLE_COPY = 1.0

type _Transfer = dict[str, Any]


def _has_data(transfer: _Transfer) -> bool:
    return float(transfer.get("progress") or 0) > 0


def _has_no_data_lately(transfer: _Transfer) -> bool:
    hours = config.dead_copy_hours if _has_data(transfer) else config.unstarted_copy_hours
    limit = int(hours) * _SECONDS_PER_HOUR
    if transfer.get("seeders"):
        limit *= _TIMES_WITH_SHARERS
    idle = transfer.get("idle_seconds")
    return bool(limit) and idle is not None and idle >= limit


def _has_data_again(transfer: _Transfer) -> bool:
    """Whatever the setting says now."""
    idle = transfer.get("idle_seconds")
    return is_complete(transfer) or (idle is not None and idle < _SECONDS_PER_HOUR)


def _looks_dead(transfer: _Transfer) -> bool:
    """What an older downloader does not tell counts as alive."""
    availability = transfer.get("availability")
    return (
        transfer.get("state") in _RUNNING_STATES
        and not is_complete(transfer)
        and transfer.get("seeders") is not None
        and availability is not None
        and availability < _WHOLE_COPY
    )


def is_dead(transfer: _Transfer) -> bool:
    return _looks_dead(transfer) and _has_no_data_lately(transfer)


def _go_on_counting(
    now: dict[str, float], before: dict[str, float], job_id: str, passed: float
) -> None:
    now[job_id] = before[job_id] + passed if job_id in before else 0.0


class DeadCopies:
    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._seen: dict[str, float] = {}
        """Seconds that each job was seen dead, without a break."""
        self._seen_alone: dict[str, float] = {}
        """The same, without a tracker that lists sharers."""
        self._last_check: float | None = None
        self._failures: Counter[str] = Counter()
        """Searches in a row that broke off, by job."""

    async def run(self) -> None:
        """Checks as often as the health poll does."""
        run_in_background()
        while True:
            interval = float(config.health_poll_interval_seconds)
            await asyncio.sleep(interval if interval > 0 else PAUSED_POLL_RECHECK_SECONDS)
            if interval > 0:
                try:
                    await self.check()
                except Exception as exc:  # noqa: BLE001 - the loop must go on
                    app_logger.warning("Dead downloads not looked at: %s", exc)

    async def check(self) -> None:
        payload = await self._ctx.torrent.transfers()
        transfers = index_transfers(payload)
        passed = self._passed_since_last_check()
        seen: dict[str, float] = {}
        seen_alone: dict[str, float] = {}
        due: list[str] = []
        for job in self._ctx.store.list_jobs():
            transfer = transfers.get((job.torrent_hash or "").lower())
            if job.torrent_hash and attention_cause(job) is AttentionCause.NOBODY_SHARES:
                self._look_again(job, transfer)
            elif transfer is not None and self._is_watched(job, transfer, payload):
                _go_on_counting(seen, self._seen, job.id, passed)
                if not transfer.get("seeders"):
                    _go_on_counting(seen_alone, self._seen_alone, job.id, passed)
                if seen_alone.get(job.id, 0.0) < SEEN_FOR_SECONDS:
                    # One answer without sharers says little.
                    transfer = transfer | {"seeders": transfer.get("seeders") or 1}
                if seen[job.id] >= SEEN_FOR_SECONDS and self._is_dead(job, transfer, payload):
                    due.append(job.id)
        self._seen, self._seen_alone = seen, seen_alone
        until = monotonic() + SECONDS_PER_CHECK
        self._failures = Counter({i: n for i, n in self._failures.items() if i in seen})
        for job_id in sorted(due, key=lambda i: self._failures[i]):
            if monotonic() >= until:
                return
            await self._deal_with(job_id)

    def _passed_since_last_check(self) -> float:
        """Not more than was watched: the computer can have slept."""
        now, last = monotonic(), self._last_check
        self._last_check = now
        if last is None:
            return 0.0
        return min(now - last, 2 * float(config.health_poll_interval_seconds))

    @staticmethod
    def _looks_dead(job: PipelineJob, transfer: _Transfer | None, payload: Any) -> bool:
        return (
            job.status in AWAITING_DOWNLOAD
            and not is_kept_waiting(job)
            and transfer is not None
            and payload.get("is_connected") is True
            and _looks_dead(transfer)
        )

    def _is_dead(self, job: PipelineJob, transfer: _Transfer | None, payload: Any) -> bool:
        return (
            self._looks_dead(job, transfer, payload) and transfer is not None and is_dead(transfer)
        )

    def _is_watched(self, job: PipelineJob, transfer: _Transfer, payload: Any) -> bool:
        """One that never started is from the beginning; one that stopped partway
        once it got no data for too long."""
        if _has_data(transfer):
            return self._is_dead(job, transfer, payload)
        return self._looks_dead(job, transfer, payload)

    def _look_again(self, job: PipelineJob, transfer: _Transfer | None) -> None:
        """It was flagged, and still runs."""
        if transfer is None:
            self._ctx.store.update_job(job.id, last_error=TORRENT_GONE_MESSAGE)
        elif _has_data_again(transfer):
            self._ctx.store.update_job(
                job.id, status=JobStatus.DOWNLOADING, last_error=None, verdict=None
            )
            app_logger.info("Download %s goes on: somebody shares it again", job.id)
        else:
            return
        self._ctx.coming_up.forget()

    async def _deal_with(self, job_id: str) -> None:
        """Not while a person does, nor the other way around."""
        item_id = f"job-{job_id}"
        handled = self._ctx.attention.being_handled
        if item_id in handled:
            return
        handled.add(item_id)
        try:
            await self._replace_or_ask(job_id)
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the rest
            app_logger.warning("Dead download %s not dealt with: %s", job_id, exc)
            self._failures[job_id] += 1
        finally:
            handled.discard(item_id)

    async def _replace_or_ask(self, job_id: str) -> None:
        """The searches before it took a while, so it is looked at afresh."""
        job, transfer = await self._still_dead(job_id)
        if transfer is None:
            return
        if self._failures[job_id] >= FAILURES_MAX or not self._may_replace(job, transfer):
            self._flag(job)
            return
        is_whole = job.media_type is MediaType.SHOW and job.episode is None
        if self._can_search(job) and await self._replace(job):
            return
        if (await self._still_dead(job_id))[1] is None:
            return
        if is_whole and is_fetched_by_follow(self._ctx, job):
            await self._go_on_in_parts(job)
        else:
            self._flag(job)

    async def _still_dead(self, job_id: str) -> tuple[PipelineJob, _Transfer | None]:
        """The job, and its transfer while that is dead."""
        payload = await self._ctx.torrent.transfers()
        job = self._ctx.store.get_job_by_id(job_id)
        transfer = index_transfers(payload).get((job.torrent_hash or "").lower())
        return job, transfer if self._is_dead(job, transfer, payload) else None

    def _may_replace(self, job: PipelineJob, transfer: _Transfer) -> bool:
        """Never what a person chose or kept waiting for, nor what has data."""
        is_own_pick = job.picked_name is not None or (
            # Auto-download did not write down its picks before. A version that a
            # person chose instead took the place of one.
            job.redo_of is None and is_fetched_by_follow(self._ctx, job)
        )
        return is_own_pick and not _has_data(transfer) and job.wait_until is None

    def _can_search(self, job: PipelineJob) -> bool:
        is_one_search = job.media_type is MediaType.MOVIE or job.season is not None
        return bool(job.tmdb_id) and is_one_search and self._dead_before(job) + 1 < COPIES_MAX

    def _dead_before(self, job: PipelineJob) -> int:
        return sum(
            other.id != job.id
            and (other.season, other.episode) == (job.season, job.episode)
            and other.verdict is Verdict.DEAD
            # One that was known to be dead was not tried again.
            and bool(other.torrent_hash or other.deleted_hash)
            for other in self._ctx.store.list_jobs_for_title(job.media_type, job.tmdb_id)
        )

    async def _replace(self, job: PipelineJob) -> bool:
        """``False`` when there is no other copy, with the job as it was."""
        ctx = self._ctx
        title = job.resolved_title or job.release_name
        stuck = job
        for _ in range(COPIES_MAX):
            try:
                copy = await find_other_copy(ctx, stuck, title=title, owner_id=job.added_by)
            except (NoOtherCopyError, OtherCopyTooLargeError):
                if stuck is job:
                    return False
                break
            if stuck is job:
                if (await self._still_dead(job.id))[1] is None:
                    return True
                self._flag(job)
            try:
                new = await take_its_place(ctx, stuck, copy)
            except AppException as exc:
                app_logger.warning("Another copy for %s did not start: %s", stuck.id, exc.detail)
                refused = ctx.store.find_replacement(stuck.id)
                if refused is None or refused.verdict is None:
                    return True
                # The same torrent under another name; the next search leaves it out.
                stuck = refused
                continue
            finally:
                ctx.coming_up.forget()
            app_logger.info("Nobody shares %s; %s takes its place", job.release_name, new.id)
            return True
        self._flag(stuck)
        return True

    async def _go_on_in_parts(self, job: PipelineJob) -> None:
        """A season goes on by episode, and a whole show by season."""
        ctx = self._ctx
        self._flag(job)
        await delete_stuck(job, store=ctx.store, torrent=ctx.torrent, jellyfin=ctx.jellyfin)
        ctx.watchlist.clear_submissions_of_job(job.tmdb_id, job.id)
        if job.season is not None:
            ctx.watchlist.set_season_mode(job.tmdb_id, job.season, SeasonFollowMode.EPISODES)
        ctx.follow_poller.wake(job.tmdb_id)
        app_logger.info("Nobody shares %s; looking for its parts", job.release_name)

    def _flag(self, job: PipelineJob) -> None:
        """It keeps running, and is not picked again."""
        self._ctx.store.update_job(
            job.id,
            status=JobStatus.NEEDS_ATTENTION,
            last_error=NOBODY_SHARES_MESSAGE,
            verdict=Verdict.DEAD,
        )
        self._ctx.coming_up.forget()

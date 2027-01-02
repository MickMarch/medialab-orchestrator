"""One answer for everything of a title that is stuck for the same reason.

It is carried out behind the page, item by item, each checked against the list as it is
then. A restart ends it: what was not reached is still on the list. See "Part 3" in
``docs/specs/title-status.md``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from medialab_contracts import (
    GROUP_ACTIONS,
    AttentionAction,
    AttentionItem,
    AttentionResult,
    GroupRun,
    MediaType,
)

from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.attention_desk import (
    STILL_STUCK,
    act,
    attention_for,
    conflict,
    taken_care_of,
)
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.metadata import remember_titles
from medialab_orchestrator.store import PipelineJob

if TYPE_CHECKING:
    from medialab_orchestrator.core.deps import AppContext

SHOWN_FOR = timedelta(minutes=10)
"""How long the card says what came of it."""
STEP_EVERY_SECONDS = 3.0
"""Each reads the downloads anew, and the downloader answers so many calls a minute."""
STOPS_WITHIN_SECONDS = 5.0
"""For the one that is being done when medialab stops."""
REASONS_MAX = 3
_WENT_WRONG = "Something went wrong."
_OTHER_REASONS = "Other problems."
_NOT_ALLOWED = "Whoever started this may not do it anymore."
_TEXTS = {
    ErrorCode.DOWNSTREAM_UNAVAILABLE: "The downloader did not do it.",
    ErrorCode.SOURCE_UNREACHABLE: "The site with the new copy did not answer.",
    ErrorCode.REDO_DELETION_FAILED: "The old download could not be deleted.",
}
"""For those whose own text is for the log."""
_STILL_STUCK_TEXT = "Still stuck."
_DONE_TEXTS = {
    AttentionAction.TRY_ANOTHER: "Another copy is on its way",
    AttentionAction.TRY_AGAIN: "Tried again",
    AttentionAction.KEEP_WAITING: "Waiting goes on",
    AttentionAction.ASK_ADMIN: "An admin is asked",
    AttentionAction.GIVE_UP: "Given up",
}

type TitleKey = tuple[MediaType, int]
type Step = Callable[[], Awaitable[None]]
"""Raises when it does not work out."""


class StepFailedError(Exception):
    """With the reason, for whoever reads the outcome."""


class RunEndedError(Exception):
    """The same would go wrong with all that are left."""


def newest_job(
    ctx: AppContext, title: TitleKey, scope: tuple[int | None, int | None]
) -> PipelineJob | None:
    jobs = ctx.store.list_jobs_for_title(*title)
    return next((job for job in jobs if (job.season, job.episode) == scope), None)


@contextmanager
def stops_when_refused(
    ctx: AppContext, title: TitleKey, scope: tuple[int | None, int | None]
) -> Iterator[None]:
    """A replaced download is deleted before the new one is sent. When the downloader
    refuses that, the run must not delete the others too."""
    before = newest_job(ctx, title, scope)
    try:
        yield
    except AppException as exc:
        after = newest_job(ctx, title, scope)
        is_new = after is not None and (before is None or after.id != before.id)
        if is_new and exc.code in _TEXTS:
            raise RunEndedError(_TEXTS[exc.code]) from exc
        raise


async def refuse_without_vpn(ctx: AppContext) -> None:
    if not await ctx.torrent.vpn_bound():
        raise conflict("The downloader has no VPN right now, so nothing can be downloaded.")


@dataclass
class _Run:
    asker: Asker
    answer: GroupRun
    ended_at: datetime | None = None


class GroupAnswers:
    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._runs: dict[TitleKey, _Run] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopping = asyncio.Event()

    def seen_by(self, asker: Asker) -> dict[TitleKey, GroupRun]:
        """For an admin all of them, for anyone else their own."""
        now = datetime.now(UTC)
        return {
            title: run.answer
            for title, run in self._runs.items()
            if (asker.is_admin or run.asker.id == asker.id)
            and (run.ended_at is None or now - run.ended_at < SHOWN_FOR)
        }

    async def start(
        self, asker: Asker, title: TitleKey, item_ids: Collection[str], action: AttentionAction
    ) -> AttentionResult:
        if action not in GROUP_ACTIONS:
            raise conflict("This is answered one by one.")
        asked = set(item_ids)
        self._ctx.coming_up.forget()
        items = [
            item
            for item in await attention_for(self._ctx, asker)
            if item.id in asked and (item.media_type, item.tmdb_id) == title
        ]
        items = [item for item in items if action in item.actions]
        if not items:
            raise taken_care_of()
        if action is AttentionAction.TRY_ANOTHER:
            await refuse_without_vpn(self._ctx)
        steps = [partial(self._answer, asker, item, action) for item in items]
        self.begin(asker, title, items[0].title, action, steps)
        text = f"Started for {len(items)}."
        left_out = len(asked) - len(items)
        if left_out:
            text += (
                f" {left_out} changed meanwhile and {'is' if left_out == 1 else 'are'} left out."
            )
        return AttentionResult(text=text)

    def begin(
        self,
        asker: Asker,
        title: TitleKey,
        name: str,
        action: AttentionAction,
        steps: Sequence[Step],
    ) -> None:
        """Awaits nothing, so that two presses cannot both start."""
        current = self._runs.get(title)
        if current is not None and current.answer.is_running:
            raise conflict("The last answer for this title is still being carried out.")
        run = _Run(asker, GroupRun(title=name, action=action, total=len(steps)))
        self._runs[title] = run
        task = asyncio.create_task(self._carry_out(run, steps))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        """What is being done is finished first: half of it would be a deleted download
        without a new one."""
        self._stopping.set()
        if not self._tasks:
            return
        _, late = await asyncio.wait(self._tasks, timeout=STOPS_WITHIN_SECONDS)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)

    async def _carry_out(self, run: _Run, steps: Sequence[Step]) -> None:
        # Leaves searches for people who wait for one.
        run_in_background()
        remember_titles()
        action = run.answer.action
        problems: Counter[str] = Counter()
        try:
            for step in steps:
                if run.answer.done and await self._is_stopped_in_pause():
                    break
                if not self._ctx.household.is_still(run.asker):
                    problems[_NOT_ALLOWED] += run.answer.total - run.answer.done
                    run.answer.done = run.answer.total
                    break
                try:
                    await step()
                except RunEndedError as exc:
                    problems[str(exc)] += 1
                    run.answer.done += 1
                    break
                except StepFailedError as exc:
                    problems[str(exc)] += 1
                except AppException as exc:
                    problems[_TEXTS.get(exc.code, exc.detail)] += 1
                except Exception as exc:  # noqa: BLE001 - the others still get their answer
                    app_logger.warning("One of several (%s) failed: %s", action.value, exc)
                    problems[_WENT_WRONG] += 1
                run.answer.done += 1
        finally:
            run.answer.text = _outcome(run.answer, problems)
            run.answer.is_running = False
            run.ended_at = datetime.now(UTC)
            self._ctx.coming_up.forget()

    async def _is_stopped_in_pause(self) -> bool:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), STEP_EVERY_SECONDS)
        return self._stopping.is_set()

    async def _answer(self, asker: Asker, item: AttentionItem, action: AttentionAction) -> None:
        if item.media_type is None:
            raise taken_care_of()
        title, scope = (item.media_type, item.tmdb_id), (item.season, item.episode)
        before = newest_job(self._ctx, title, scope)
        with stops_when_refused(self._ctx, title, scope):
            result = await act(self._ctx, asker, item.id, action)
        job = newest_job(self._ctx, title, scope)
        if action is AttentionAction.ASK_ADMIN or job is None or job.status not in STILL_STUCK:
            return
        is_handed_on = before is not None and before.id == job.id
        if action is AttentionAction.TRY_ANOTHER and is_handed_on:
            # There is no other copy, and an admin hears of it.
            raise StepFailedError(result.text)
        raise StepFailedError(_STILL_STUCK_TEXT)


def _outcome(run: GroupRun, problems: Counter[str]) -> str:
    """``Another copy is on its way: 12 of 15. 3: No other good copy can be found.``"""
    told = problems.most_common(REASONS_MAX)
    left_out = problems.total() - sum(count for _, count in told)
    reasons = [*told, (_OTHER_REASONS, left_out)] if left_out else told
    worked = run.done - problems.total()
    text = f"{_DONE_TEXTS[run.action]}: {worked} of {run.total}."
    text += "".join(f" {count}: {reason}" for reason, count in reasons)
    left = run.total - run.done
    return f"{text} The other {left} were left as they are." if left else text

"""One answer for everything of a title that is stuck for the same reason.

It is carried out behind the page, item by item, each checked against the list as it is
then. A restart ends it: what was not reached is still on the list. See "Part 3" in
``docs/specs/title-status.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Sequence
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
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.attention_desk import (
    STILL_STUCK,
    act,
    attention_for,
    conflict,
    taken_care_of,
)
from medialab_orchestrator.services.household import Asker

if TYPE_CHECKING:
    from medialab_orchestrator.core.deps import AppContext

SHOWN_FOR = timedelta(minutes=10)
"""How long the card says what came of it."""
_WENT_WRONG = "Something went wrong."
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
        self.begin(asker, title, action, [partial(self._answer, asker, i, action) for i in items])
        text = f"Working on {len(items)}."
        left_out = len(asked) - len(items)
        if left_out:
            text += (
                f" {left_out} changed meanwhile and {'is' if left_out == 1 else 'are'} left out."
            )
        return AttentionResult(text=text)

    def begin(
        self, asker: Asker, title: TitleKey, action: AttentionAction, steps: Sequence[Step]
    ) -> None:
        """Awaits nothing, so that two presses cannot both start."""
        current = self._runs.get(title)
        if current is not None and current.answer.is_running:
            raise conflict("The last answer for this title is still being carried out.")
        run = _Run(asker, GroupRun(action=action, total=len(steps)))
        self._runs[title] = run
        task = asyncio.create_task(self._carry_out(run, steps))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _carry_out(self, run: _Run, steps: Sequence[Step]) -> None:
        # Leaves searches for people who wait for one.
        run_in_background()
        action = run.answer.action
        problems: Counter[str] = Counter()
        try:
            for step in steps:
                try:
                    await step()
                except StepFailedError as exc:
                    problems[str(exc)] += 1
                except AppException as exc:
                    problems[exc.detail] += 1
                except Exception as exc:  # noqa: BLE001 - the others still get their answer
                    app_logger.warning("One of several (%s) failed: %s", action.value, exc)
                    problems[_WENT_WRONG] += 1
                run.answer.done += 1
        finally:
            run.answer.text = _outcome(action, run.answer.done, problems)
            run.answer.is_running = False
            run.ended_at = datetime.now(UTC)
            self._ctx.coming_up.forget()

    async def _answer(self, asker: Asker, item: AttentionItem, action: AttentionAction) -> None:
        await act(self._ctx, asker, item.id, action)
        if action is not AttentionAction.ASK_ADMIN and self._is_still_stuck(item):
            raise StepFailedError(_STILL_STUCK_TEXT)

    def _is_still_stuck(self, item: AttentionItem) -> bool:
        """By the latest download of the same: another copy is a new one."""
        if item.media_type is None:
            return False
        jobs = [
            job
            for job in self._ctx.store.list_jobs_for_title(item.media_type, item.tmdb_id)
            if (job.season, job.episode) == (item.season, item.episode)
        ]
        # The newest is first.
        return bool(jobs) and jobs[0].status in STILL_STUCK


def _outcome(action: AttentionAction, done: int, problems: Counter[str]) -> str:
    """``Another copy is on its way: 12 of 15. 3: No other good copy can be found.``"""
    worked = done - problems.total()
    reasons = "".join(f" {count}: {text}" for text, count in problems.most_common())
    return f"{_DONE_TEXTS[action]}: {worked} of {done}.{reasons}"

"""How work that nobody waits for shares the limits of a worker service."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from time import monotonic

WAIT_SECONDS = 20.0
"""Before a refused call is made again."""
WAITS_MAX = 4
"""Together longer than the minute that a limit counts."""
SECONDS_PER_SEARCH = 4.0
"""Keeps a part of the searches per minute free for people."""

_is_background: ContextVar[bool] = ContextVar("is_background", default=False)
_is_patient: ContextVar[bool] = ContextVar("is_patient", default=False)


def run_in_background() -> None:
    """From here on the calls of this task wait for their turn."""
    _is_background.set(True)


def is_background() -> bool:
    return _is_background.get()


def wait_when_refused() -> None:
    """For what a person asks several times in a row: no turns, but a call that is
    refused for coming too soon waits like one in the background."""
    _is_patient.set(True)


def waits_when_refused() -> bool:
    return _is_patient.get() or is_background()


class SearchPace:
    """Spreads the searches of all background tasks."""

    def __init__(self) -> None:
        self._next = 0.0

    async def turn(self) -> None:
        if not is_background():
            return
        now = monotonic()
        mine = max(now, self._next)
        self._next = mine + SECONDS_PER_SEARCH
        if mine > now:
            await asyncio.sleep(mine - now)

"""An answer that takes a while, kept for everybody who asks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from medialab_orchestrator.core.logger import app_logger


class Kept[T]:
    """Fresh for ``fresh_for`` seconds after it was read. An older answer is given
    all the same with ``is_old_given``, and read anew behind it; without, whoever
    asks waits for the new one. However many ask, one reading goes on."""

    def __init__(
        self,
        what: str,
        read: Callable[[], Awaitable[T]],
        *,
        fresh_for: float,
        is_old_given: bool = False,
    ) -> None:
        self._what = what
        self._read = read
        self._fresh_for = fresh_for
        self._is_old_given = is_old_given
        self._last: tuple[float, T] | None = None
        self._changes = 0
        self._reading = asyncio.Lock()
        self._behind: asyncio.Task[None] | None = None
        self.has_failed = False
        """Whether the last reading did."""

    async def current(self) -> T:
        if self._is_old_given and self._last is not None:
            if not self._is_fresh() and (self._behind is None or self._behind.done()):
                self._behind = asyncio.create_task(self.renew())
            return self._last[1]
        async with self._reading:
            if self._last is not None and self._is_fresh():
                return self._last[1]
            return await self._read_anew()

    def _is_fresh(self) -> bool:
        return self._last is not None and monotonic() - self._last[0] < self._fresh_for

    async def renew(self) -> None:
        """Read it now, unless that was done while waiting. Never raises."""
        try:
            async with self._reading:
                if not self._is_fresh():
                    await self._read_anew()
        except Exception as exc:  # noqa: BLE001 - what is kept stays
            app_logger.warning("%s not read anew: %s", self._what, exc)

    async def _read_anew(self) -> T:
        changes = self._changes
        try:
            found = await self._read()
        except Exception:
            self.has_failed = True
            raise
        self.has_failed = False
        if changes == self._changes:
            self._last = monotonic(), found
        elif self._is_old_given and self._last is None:
            self._last = float("-inf"), found
        return found

    def forget(self) -> None:
        """Something was changed, so what is kept is old from now on, and so is
        what is being read."""
        self._changes += 1
        if self._last is not None:
            self._last = (float("-inf"), self._last[1]) if self._is_old_given else None

    async def correct(self, change: Callable[[T], Awaitable[T]]) -> bool:
        """Change what is kept until it is read anew. ``False`` when it was read
        anew meanwhile, and that is not changed."""
        if self._last is None:
            return True
        kept = self._last[1]
        changed = await change(kept)
        if self._last is None or self._last[1] is not kept:
            return False
        self._last = self._last[0], changed
        return True

    def stop(self) -> None:
        if self._behind is not None:
            self._behind.cancel()

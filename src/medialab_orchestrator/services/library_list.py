"""The list of the library as it is looked at. See ``docs/specs/fast-library-one-card.md``.

Jellyfin takes seconds to list everything. What decides about a deletion never
comes from here: that is read when it is asked."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import NamedTuple

from medialab_contracts import LibraryTitle, LibraryTitlesResponse

from medialab_orchestrator.clients import JellyfinClient
from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.kept import Kept
from medialab_orchestrator.services.library import titles_still_there

FRESH_SECONDS = 60.0
_READ_AT_START = (0.0,)
READ_AFTER_A_CHANGE = (15.0, 75.0, 180.0)
"""Seconds between the readings after Jellyfin was told of a change. By default it
waits a minute for more changes before it looks."""
RETRY_SECONDS = 60.0
_DETAILS = {"genres", "people", "rating", "runtime_minutes", "is_ended", "is_watched"}


class _Reading(NamedTuple):
    titles: list[LibraryTitle]
    read_at: datetime


async def _still_there(reading: _Reading) -> _Reading:
    return reading._replace(titles=await titles_still_there(reading.titles))


async def _happens(event: asyncio.Event, within: float) -> bool:
    try:
        await asyncio.wait_for(event.wait(), within)
    except TimeoutError:
        return False
    return True


class LibraryList:
    def __init__(self, jellyfin: JellyfinClient) -> None:
        self._jellyfin = jellyfin
        self._kept = Kept[_Reading](
            "The library", self._read, fresh_for=FRESH_SECONDS, is_old_given=True
        )
        self._deletions = 0
        self._deletions_seen = 0
        self._correcting = asyncio.Lock()
        self._changed: asyncio.Event | None = None
        jellyfin.on_scan = self.after_scan

    async def _read(self) -> _Reading:
        found = await self._jellyfin.library_titles(details=True)
        return await _still_there(_Reading(found.titles, datetime.now(UTC)))

    async def titles(self, *, details: bool = False) -> LibraryTitlesResponse:
        reading = await self._kept.current()
        if self._deletions_seen != self._deletions:
            await self._take_off_deleted()
            reading = await self._kept.current()
        titles = reading.titles
        if not details:
            titles = [LibraryTitle(**t.model_dump(exclude=_DETAILS)) for t in titles]
        return LibraryTitlesResponse(
            titles=titles, outdated_since=reading.read_at if self._kept.has_failed else None
        )

    async def _take_off_deleted(self) -> None:
        """Whoever asks meanwhile waits for it, too."""
        async with self._correcting:
            while self._deletions_seen != self._deletions:
                deletions = self._deletions
                try:
                    is_kept = await self._kept.correct(_still_there)
                except OSError as exc:
                    # The next visit looks again.
                    app_logger.warning("The media folder could not be read: %s", exc.strerror)
                    return
                if is_kept:
                    self._deletions_seen = deletions

    def after_scan(self, *, is_deletion: bool) -> None:
        """Jellyfin was told that something came or went."""
        self._deletions += is_deletion
        self._kept.forget()
        if self._changed is not None:
            self._changed.set()

    async def run(self) -> None:
        """Read it at the start and after each change, so that no visit waits, and
        after a failure until it works again."""
        run_in_background()
        self._changed = changed = asyncio.Event()
        pauses: tuple[float, ...] = _READ_AT_START
        while True:
            for pause in pauses:
                if await _happens(changed, pause):
                    break
                self._kept.forget()
                await self._kept.renew()
            while not await _happens(changed, RETRY_SECONDS):
                if self._kept.has_failed:
                    await self._kept.renew()
            changed.clear()
            pauses = READ_AFTER_A_CHANGE

    def stop(self) -> None:
        self._kept.stop()

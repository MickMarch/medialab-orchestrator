"""The list of the library as it is looked at. See ``docs/specs/fast-library-one-card.md``.

Jellyfin takes seconds to list everything. What decides about a deletion never
comes from here: that is read when it is asked."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from medialab_contracts import LibraryTitle, LibraryTitlesResponse

from medialab_orchestrator.clients import JellyfinClient
from medialab_orchestrator.services.kept import Kept
from medialab_orchestrator.services.library import titles_still_there

FRESH_SECONDS = 60.0
_READ_AT_START = (0.0,)
READ_AFTER_A_CHANGE = (15.0, 75.0, 180.0)
"""Seconds between the readings after Jellyfin was told of a change. By default it
waits a minute for more changes before it looks."""
_DETAILS = {"genres", "people", "rating", "runtime_minutes", "is_ended", "is_watched"}


class LibraryList:
    def __init__(self, jellyfin: JellyfinClient) -> None:
        self._jellyfin = jellyfin
        self._kept = Kept[list[LibraryTitle]](
            "The library", self._read, fresh_for=FRESH_SECONDS, is_old_given=True
        )
        self._read_at: datetime | None = None
        self._has_deletion = False
        self._changed: asyncio.Event | None = None
        jellyfin.on_scan = self.after_scan

    async def _read(self) -> list[LibraryTitle]:
        found = await self._jellyfin.library_titles(details=True)
        titles = await titles_still_there(found.titles)
        self._read_at = datetime.now(UTC)
        return titles

    async def titles(self, *, details: bool = False) -> LibraryTitlesResponse:
        if self._has_deletion:
            self._has_deletion = False
            await self._kept.correct(titles_still_there)
        titles = await self._kept.current()
        if not details:
            titles = [LibraryTitle(**t.model_dump(exclude=_DETAILS)) for t in titles]
        return LibraryTitlesResponse(
            titles=titles, outdated_since=self._read_at if self._kept.has_failed else None
        )

    def after_scan(self, *, is_deletion: bool) -> None:
        """Jellyfin was told that something came or went."""
        self._has_deletion = self._has_deletion or is_deletion
        self._kept.forget()
        if self._changed is not None:
            self._changed.set()

    async def run(self) -> None:
        """Read it at the start and after each change, so that no visit waits."""
        self._changed = changed = asyncio.Event()
        pauses: tuple[float, ...] = _READ_AT_START
        while True:
            for pause in pauses:
                try:
                    await asyncio.wait_for(changed.wait(), pause)
                    break
                except TimeoutError:
                    self._kept.forget()
                    await self._kept.renew()
            await changed.wait()
            changed.clear()
            pauses = READ_AFTER_A_CHANGE

    def stop(self) -> None:
        self._kept.stop()

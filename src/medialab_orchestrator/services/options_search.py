"""Looking for other copies than the usual rules take, when an admin asks for it.

It only looks: what was found is on the card of the title, and starts once somebody
accepts it. Kept in memory, so a restart forgets it. See "Part 3" in
``docs/specs/title-status.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from medialab_contracts import (
    AttentionAction,
    AttentionItem,
    AttentionResult,
    BestDownloadRequest,
    FoundCopy,
    OptionsSearch,
    OptionsSearchRequest,
    SearchOption,
)

from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.another_copy import OtherCopy, failed_for, take_its_place
from medialab_orchestrator.services.attention_desk import (
    STILL_STUCK,
    attention_for,
    conflict,
    taken_care_of,
)
from medialab_orchestrator.services.attention_items import job_of, size_text
from medialab_orchestrator.services.best_download import CopySearch, preferred_resolution
from medialab_orchestrator.services.download import (
    create_submitted_job,
    pick_request,
    pick_size,
    submit_job,
)
from medialab_orchestrator.services.group_answers import (
    StepFailedError,
    TitleKey,
    refuse_without_vpn,
    stops_when_refused,
)
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.metadata import remember_titles, resolve_title_year
from medialab_orchestrator.services.shows import running_job_ids

if TYPE_CHECKING:
    from medialab_orchestrator.core.deps import AppContext

FOUND_FOR = timedelta(hours=1)
"""How long what was found can be used: sharers come and go."""
_NO_RESOLUTION = "Other"
_TAKEN_MEANWHILE = "Already on its way or in the library."
_DID_NOT_START = "The download did not start."


@dataclass(frozen=True)
class _Target:
    season: int | None
    episode: int | None
    item: AttentionItem | None = None
    """The stuck download that the copy takes the place of."""


@dataclass
class _Search:
    title: TitleKey
    name: str
    state: OptionsSearch
    copies: list[tuple[_Target, OtherCopy]] = field(default_factory=list)
    ended_at: datetime | None = None
    task: asyncio.Task[None] | None = None

    @property
    def is_usable(self) -> bool:
        return self.ended_at is None or datetime.now(UTC) - self.ended_at < FOUND_FOR


class OptionsSearches:
    """One at a time, whoever asks: it takes turns with Auto-download."""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._search: _Search | None = None

    def seen_by(self, asker: Asker) -> dict[TitleKey, OptionsSearch]:
        search = self._search
        if search is None or not asker.is_admin or not search.is_usable:
            return {}
        return {search.title: search.state}

    async def start(
        self, asker: Asker, title: TitleKey, request: OptionsSearchRequest
    ) -> AttentionResult:
        self._ctx.coming_up.forget()
        targets, name = await self._targets(asker, title, request)
        if not targets:
            raise taken_care_of()
        # Nothing is awaited from here on, so that two presses cannot both start.
        if self._search is not None and self._search.state.is_running:
            raise conflict("Another search is still going on. Try again when it is done.")
        media_type, tmdb_id = title
        state = OptionsSearch(
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=name,
            options=request.options,
            total=len(targets),
        )
        search = _Search(title, name, state)
        _describe(state)
        self._search = search
        search.task = asyncio.create_task(self._look(search, targets))
        return AttentionResult(text=f"The search for {len(targets)} has started.")

    async def forget(self, title: TitleKey) -> AttentionResult:
        search = self._search
        if search is not None and search.title == title:
            self._search = None
            await _end(search)
        return AttentionResult(text="Nothing was changed.")

    async def stop(self) -> None:
        if self._search is not None:
            await _end(self._search)

    async def accept(self, asker: Asker, title: TitleKey) -> AttentionResult:
        search = self._search
        if search is None or search.title != title or not search.is_usable:
            raise conflict("What was found is too old by now. Search again.")
        if search.state.is_running:
            raise conflict("The search is still going on.")
        if not search.copies:
            raise conflict("Nothing was found.")
        await refuse_without_vpn(self._ctx)
        if self._search is not search:
            raise taken_care_of()
        steps = [partial(self._get, asker, title, *found) for found in search.copies]
        self._ctx.group_answers.begin(asker, title, search.name, AttentionAction.TRY_ANOTHER, steps)
        self._search = None
        return AttentionResult(text=f"Started for {len(steps)}.")

    # Looking

    async def _targets(
        self, asker: Asker, title: TitleKey, request: OptionsSearchRequest
    ) -> tuple[list[_Target], str]:
        """What of it is still stuck or missing, in episode order."""
        ids = set(request.item_ids)
        targets, name = [], ""
        for item in await attention_for(self._ctx, asker):
            is_asked = item.id in ids and (item.media_type, item.tmdb_id) == title
            if is_asked and AttentionAction.TRY_ANOTHER in item.actions:
                targets.append(_Target(item.season, item.episode, item))
                name = item.title
        asked = {(key.season, key.episode) for key in request.episodes}
        page = await self._ctx.coming_up.current()
        for card in (*page.downloading, *page.waiting, *page.ready, *page.others):
            if (card.media_type, card.tmdb_id) == title:
                name = name or card.title
                targets += [
                    _Target(part.season, part.episode)
                    for part in card.not_found
                    if (part.season, part.episode) in asked
                ]
        return sorted(targets, key=lambda t: (t.season or 0, t.episode or 0)), name

    async def _look(self, search: _Search, targets: list[_Target]) -> None:
        run_in_background()
        remember_titles()
        state = search.state
        try:
            media_type, tmdb_id = search.title
            known, year = await resolve_title_year(self._ctx.torrent, media_type, tmdb_id)
            for target in targets:
                try:
                    await self._look_for(search, target, known or search.name, year or None)
                except Exception as exc:  # noqa: BLE001 - the others are still looked for
                    app_logger.warning("No other copy looked for: %s", exc)
                state.done += 1
                _describe(state)
        finally:
            state.is_running = False
            _describe(state)
            search.ended_at = datetime.now(UTC)

    async def _look_for(
        self, search: _Search, target: _Target, name: str, year: int | None
    ) -> None:
        ctx, (media_type, tmdb_id) = self._ctx, search.title
        request = BestDownloadRequest(
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=name,
            year=year,
            season=target.season,
            episode=target.episode,
        )
        copies = await CopySearch.of(
            request,
            year=year,
            resolution=preferred_resolution(request, ctx.watchlist),
            store=ctx.store,
            watchlist=ctx.watchlist,
            torrent=ctx.torrent,
        )
        options = search.state.options
        found = await copies.pick(
            fallback=True,
            exclude=failed_for(ctx, media_type, tmdb_id, target.season, target.episode),
            lower_quality=SearchOption.LOWER_QUALITY in options,
            any_seeders=SearchOption.FEWER_SHARERS in options,
        )
        if found is None:
            return
        download = pick_request(
            found,
            media_type=media_type,
            tmdb_id=tmdb_id,
            season=target.season,
            episode=target.episode,
        )
        size = pick_size(found)
        search.copies.append((target, OtherCopy(download, size, is_capture=False)))
        resolution = found.get("resolution")
        search.state.found.append(
            FoundCopy(
                season=target.season,
                episode=target.episode,
                release_name=download.release_name,
                resolution=None if resolution == _NO_RESOLUTION else resolution,
                size_bytes=size or 0,
                seeders=int(found.get("nbSeeders") or 0),
                arrived=(target.item.progress or 0) if target.item is not None else 0,
            )
        )

    # Getting what was found

    async def _get(self, asker: Asker, title: TitleKey, target: _Target, copy: OtherCopy) -> None:
        with stops_when_refused(self._ctx, title, (target.season, target.episode)):
            if target.item is None:
                await self._get_missing(asker, title, target, copy)
            else:
                await self._replace(target.item, copy)
        self._ctx.coming_up.forget()

    async def _replace(self, item: AttentionItem, copy: OtherCopy) -> None:
        handled = self._ctx.attention.being_handled
        if item.id in handled:
            raise taken_care_of()
        handled.add(item.id)
        try:
            stuck = job_of(self._ctx, item)
            if stuck is None:
                raise taken_care_of()
            job = await take_its_place(self._ctx, stuck, copy)
        finally:
            handled.discard(item.id)
        if job.status in STILL_STUCK:
            raise StepFailedError(_DID_NOT_START)

    async def _get_missing(
        self, asker: Asker, title: TitleKey, target: _Target, copy: OtherCopy
    ) -> None:
        ctx, (media_type, tmdb_id) = self._ctx, title
        scope = target.season, target.episode
        jobs = [
            job
            for job in ctx.store.list_jobs_for_title(media_type, tmdb_id)
            if (job.season, job.episode) in (scope, (target.season, None), (None, None))
        ]
        if running_job_ids(jobs):
            raise StepFailedError(_TAKEN_MEANWHILE)
        item = ctx.watchlist.get(media_type, tmdb_id)
        if item is None:
            # It was taken off the list since.
            raise taken_care_of()
        job = create_submitted_job(
            ctx.store,
            copy.download,
            added_by=item.added_by.id if item.added_by else asker.id,
            size_bytes=copy.size_bytes,
            is_picked=True,
        )
        job = await submit_job(
            job, copy.download, store=ctx.store, torrent=ctx.torrent, refuse_known=True
        )
        if target.season is not None and target.episode is not None:
            # As one that Auto-download sent itself.
            ctx.watchlist.record_submission(tmdb_id, target.season, target.episode, job.id)
        if job.status in STILL_STUCK:
            raise StepFailedError(_DID_NOT_START)


def _describe(search: OptionsSearch) -> None:
    found, total = search.found, search.total
    if search.is_running:
        search.text = f"Looking for other copies: {search.done} of {total}"
        return
    search.text = f"Other copies found for {len(found)} of {total}"
    if not found:
        search.details = "Nothing was found."
        return
    counts = Counter(copy.resolution or "lower quality" for copy in found)
    which = ", ".join(f"{count} in {quality}" for quality, count in counts.items())
    search.details = f"{size_text(sum(copy.size_bytes for copy in found))}: {which}."
    if arrived := sum(copy.arrived > 0 for copy in found):
        search.details += (
            f" {arrived} of these had partly arrived. That part is deleted once you get them."
        )
    search.details += (
        " Search sites often list sharers that are gone, so some of these may not work either."
    )


async def _end(search: _Search) -> None:
    if search.task is not None:
        search.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await search.task

"""The Coming Up page: jobs, the list and its release dates, grouped by title.

A title is in the first group that applies: downloading, waiting, ready to
watch, not out yet. See "Part 2" in ``docs/specs/household.md``."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from medialab_contracts import (
    AddedBy,
    AttentionCause,
    AttentionItem,
    AttentionKind,
    ComingUpCard,
    ComingUpPart,
    ComingUpResponse,
    FollowedTitle,
    FollowLevel,
    MediaType,
    MovieStage,
    PartState,
    ShowOrigin,
    TitleDetail,
    UpcomingRelease,
    UpcomingResponse,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.schemas.jobs import JobView
from medialab_orchestrator.services.deletion import SETTLED_STATUSES
from medialab_orchestrator.services.household import Asker, Household
from medialab_orchestrator.services.movies import movie_stage
from medialab_orchestrator.services.progress import AWAITING_DOWNLOAD, with_progress
from medialab_orchestrator.services.release_news import level_of
from medialab_orchestrator.services.releases import ReleaseReader
from medialab_orchestrator.store import JobStatus, JobStore, WatchlistStore
from medialab_orchestrator.store.limit_requests import LimitRequest, LimitRequestStore
from medialab_orchestrator.store.notifications import NotificationStore
from medialab_orchestrator.store.releases import TitleKey
from medialab_orchestrator.store.watchlist import WantedEpisode

READY_FOR = timedelta(days=7)
# A download of a title that is not on the list brings no name or poster.
_LOOKUPS_PER_VISIT = 10
_LOOKUP_TIMEOUT_SECONDS = 3.0
_LOOKUP_RETRY = timedelta(minutes=10)
_ORIGIN_KEPT_FOR = timedelta(days=1)
_COMPLETE = 1.0
# Several open pages share one reading.
_KEPT_FOR = timedelta(seconds=3)
_PLACING_CAUSES = frozenset({AttentionCause.RENAME, AttentionCause.SCAN})
"""Failures after the download itself was complete."""

CardKey = tuple[MediaType, int, str]
"""A download without a title is a card of its own, told apart by its job."""


def _card_key(job: JobView) -> CardKey:
    return job.media_type, job.tmdb_id, "" if job.tmdb_id else job.id


def is_stuck(job: JobView) -> bool:
    """Nothing happens to it by itself. The health poll tries other failed jobs
    again, but not one that has no torrent."""
    return job.status is JobStatus.NEEDS_ATTENTION or (
        job.status is JobStatus.FAILED and job.torrent_hash is None
    )


def part_state(job: JobView) -> PartState:
    if job.status is JobStatus.DONE:
        return PartState.READY
    if job.status is JobStatus.FAILED:
        is_placing = job.attention_cause in _PLACING_CAUSES
        return PartState.FINISHING if is_placing else PartState.WAITING
    is_complete = job.progress is not None and job.progress.progress >= _COMPLETE
    if is_complete or job.status not in AWAITING_DOWNLOAD:
        return PartState.FINISHING
    if job.status is JobStatus.DOWNLOAD_SUBMITTED:
        return PartState.WAITING
    return PartState.DOWNLOADING


def _brings(job: JobView, wanted: WantedEpisode) -> bool:
    if job.season is None:
        return True
    if job.episode is None:
        return job.season == wanted.pack_season
    return (job.season, job.episode) == (wanted.season, wanted.episode)


def parts_of(jobs: Iterable[JobView]) -> list[ComingUpPart]:
    """In episode order. What is ready is left out while another copy of the
    same comes in, and listed once however many copies there are."""
    parts = [
        ComingUpPart(
            job_id=job.id,
            season=job.season,
            episode=job.episode,
            state=part_state(job),
            progress=job.progress,
        )
        for job in jobs
    ]
    seen = {(p.season, p.episode) for p in parts if p.state is not PartState.READY}
    kept = []
    for part in parts:
        scope = part.season, part.episode
        if part.state is PartState.READY:
            if scope in seen:
                continue
            seen.add(scope)
        kept.append(part)
    return sorted(kept, key=lambda p: (p.season or 0, p.episode or 0))


def _without(upcoming: UpcomingResponse, shown: set[TitleKey]) -> UpcomingResponse:
    """One entry per title: its first date, and none for a title shown elsewhere."""
    taken = shown | {(m.media_type, m.tmdb_id) for m in upcoming.in_cinemas}

    def is_new(title: FollowedTitle) -> bool:
        return (title.media_type, title.tmdb_id) not in shown

    releases = []
    for release in upcoming.releases:
        key = release.media_type, release.tmdb_id
        if key not in taken:
            taken.add(key)
            releases.append(release)
    return UpcomingResponse(
        releases=releases,
        in_cinemas=[movie for movie in upcoming.in_cinemas if is_new(movie)],
        undated=[title for title in upcoming.undated if is_new(title)],
        ended=[title for title in upcoming.ended if is_new(title)],
        read_at=upcoming.read_at,
    )


class ComingUpPage(ComingUpResponse):
    """As it was read for everyone. The names are filled in for each visit."""

    delayed: list[ComingUpCard] = []
    """Titles of which there is only a problem. An admin sees that instead."""


def page_for(
    asker: Asker, page: ComingUpPage, household: Household, attention: list[AttentionItem]
) -> ComingUpResponse:
    """The page as this person sees it, with the items that are for them."""
    names = household.names()
    theirs = {(item.media_type, item.tmdb_id) for item in attention}

    def named(entries: list[ComingUpCard]) -> list[ComingUpCard]:
        return [
            entry.model_copy(update={"added_by": names.get(entry.added_by.id)})
            if entry.added_by
            else entry
            for entry in entries
        ]

    delayed = [card for card in page.delayed if (card.media_type, card.tmdb_id) not in theirs]
    waiting = page.waiting if asker.is_admin else [*page.waiting, *delayed]
    shown = {(card.media_type, card.tmdb_id) for card in waiting}
    return ComingUpResponse(
        attention=attention,
        downloading=named(page.downloading),
        waiting=named(waiting),
        ready=named(page.ready),
        out_now=page.out_now,
        not_out=_without(page.not_out, shown),
    )


def _added_by(owner_id: str | None) -> AddedBy | None:
    return AddedBy(id=owner_id, name="") if owner_id else None


@dataclass
class _Page:
    """What was read for one visit."""

    items: dict[TitleKey, WatchlistItem]
    details: dict[TitleKey, TitleDetail]
    next_release: dict[TitleKey, UpcomingRelease]
    in_cinemas: set[TitleKey]
    looking_for: dict[TitleKey, int]
    countries: dict[TitleKey, str | None] = field(default_factory=dict)
    """Of shows that share their name with another."""
    attention: list[AttentionItem] = field(default_factory=list)

    def with_country[T: (AttentionItem, ComingUpCard, FollowedTitle)](self, entry: T) -> T:
        country = (
            self.countries.get((entry.media_type, entry.tmdb_id)) if entry.media_type else None
        )
        return entry.model_copy(update={"country": country}) if country else entry

    def name(self, key: TitleKey, job: JobView | None = None) -> tuple[str, str | None]:
        known = self.items.get(key) or self.details.get(key)
        if known is not None:
            return known.title, known.year
        assert job is not None
        year = str(job.resolved_year) if job.resolved_year else None
        return job.resolved_title or job.release_name, year

    def owner(self, key: TitleKey) -> AddedBy | None:
        item = self.items.get(key)
        return item.added_by if item else None

    def marks(self, key: TitleKey) -> dict[str, Any]:
        """What a card says about a problem with its title."""
        kinds = {a.kind for a in self.attention if (a.media_type, a.tmdb_id) == key}
        return {
            "waits_for_admin": AttentionKind.OVER_LIMIT in kinds,
            "is_delayed": bool(kinds - {AttentionKind.OVER_LIMIT}),
        }

    def problem_card(self, problem: AttentionItem) -> ComingUpCard:
        assert problem.media_type is not None
        key = problem.media_type, problem.tmdb_id
        known = self.items.get(key) or self.details.get(key)
        return ComingUpCard(
            media_type=problem.media_type,
            tmdb_id=problem.tmdb_id,
            title=problem.title,
            year=problem.year,
            poster_path=known.poster_path if known else None,
            added_by=self.owner(key) or problem.added_by,
            **self.marks(key),
        )

    def card(self, key: TitleKey, jobs: list[JobView]) -> ComingUpCard:
        title, year = self.name(key, jobs[0] if jobs else None)
        item, known = self.items.get(key), self.items.get(key) or self.details.get(key)
        return ComingUpCard(
            media_type=key[0],
            tmdb_id=key[1],
            title=title,
            year=year,
            poster_path=known.poster_path if known else None,
            level=level_of(item) if item else None,
            in_cinemas=key in self.in_cinemas,
            parts=parts_of(jobs),
            looking_for=self.looking_for.get(key, 0),
            next_release=self.next_release.get(key),
            added_by=self.owner(key) or next((_added_by(j.added_by) for j in jobs), None),
            **self.marks(key),
        )


class _LookUps[T]:
    """Something TMDB knows of titles, asked a few at a time and kept."""

    def __init__(self, what: str, kept_for: timedelta | None = None) -> None:
        """What is older than ``kept_for`` is used until it was asked again."""
        self.known: dict[TitleKey, T] = {}
        self._kept_for = kept_for
        self._what = what
        self._ask_after: dict[TitleKey, datetime] = {}

    async def read(self, keys: set[TitleKey], ask: Callable[[TitleKey], Awaitable[T]]) -> None:
        async def one(key: TitleKey) -> None:
            try:
                async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
                    self.known[key] = await ask(key)
                if self._kept_for is not None:
                    self._ask_after[key] = datetime.now(UTC) + self._kept_for
            except (AppException, TimeoutError, ValueError) as exc:
                self._ask_after[key] = datetime.now(UTC) + _LOOKUP_RETRY
                app_logger.info("No %s for %s %s: %s", self._what, key[0].value, key[1], exc)

        now = datetime.now(UTC)
        settled = set(self.known) if self._kept_for is None else set()
        unknown = {k for k in keys - settled if self._ask_after.get(k, now) <= now}
        wanted = sorted(unknown)[:_LOOKUPS_PER_VISIT]
        await asyncio.gather(*(one(key) for key in wanted))


class ComingUpReader:
    def __init__(
        self,
        *,
        store: JobStore,
        watchlist: WatchlistStore,
        notifications: NotificationStore,
        releases: ReleaseReader,
        torrent_client: TorrentDownloaderClient,
    ) -> None:
        self._store = store
        self._limit_requests = LimitRequestStore(store)
        self._watchlist = watchlist
        self._notifications = notifications
        self._releases = releases
        self._torrent = torrent_client
        self._details = _LookUps[TitleDetail]("details")
        self._origins = _LookUps[ShowOrigin]("origin", kept_for=_ORIGIN_KEPT_FOR)
        self._last: tuple[datetime, ComingUpPage] | None = None
        self._reading = asyncio.Lock()
        self._changes = 0

    async def current(self) -> ComingUpPage:
        """The page as it was read within the last seconds, or now."""
        async with self._reading:
            if self._last is None or datetime.now(UTC) - self._last[0] > _KEPT_FOR:
                changes = self._changes
                page = await self.read()
                if changes != self._changes:
                    return page
                self._last = datetime.now(UTC), page
            return self._last[1]

    def forget(self) -> None:
        """Something was changed: the next visit reads it."""
        self._changes += 1
        self._last = None

    async def read(self) -> ComingUpPage:
        finished = self._notifications.ready_jobs(datetime.now(UTC) - READY_FOR)
        jobs = await self._jobs(finished)
        items = {
            (item.media_type, item.tmdb_id): item
            for item in self._watchlist.list(kind=WatchlistKind.FOLLOWING)
        }
        over_limit = [r for r in self._limit_requests.all() if _still_counts(r, items)]
        asked = {(r.media_type, r.tmdb_id) for r in over_limit}
        titles = asked.union((j.media_type, j.tmdb_id) for j in jobs if j.tmdb_id)
        shows = {key for key in titles | set(items) if key[0] is MediaType.SHOW}
        await asyncio.gather(
            self._details.read(titles - set(items), lambda key: self._torrent.title_detail(*key)),
            self._origins.read(shows, lambda key: self._torrent.show_origin(key[1])),
        )
        upcoming = self._releases.upcoming()
        next_release: dict[TitleKey, UpcomingRelease] = {}
        for release in upcoming.releases:
            next_release.setdefault((release.media_type, release.tmdb_id), release)
        page = _Page(
            items=items,
            details=self._details.known,
            next_release=next_release,
            in_cinemas={(m.media_type, m.tmdb_id) for m in upcoming.in_cinemas},
            looking_for={},
            countries={key: origin.country for key, origin in self._origins.known.items()},
        )
        page.attention = [_stuck_item(page, job) for job in jobs if is_stuck(job)]
        page.attention += [_over_limit_item(request) for request in over_limit]
        self._add_shows(page, jobs, finished)
        self._add_movies(page)
        return _grouped(page, [job for job in jobs if not is_stuck(job)], upcoming)

    async def _jobs(self, finished: Iterable[str]) -> list[JobView]:
        """The unfinished ones, then what finished in the last days, newest first."""
        jobs = self._store.list_jobs()
        done = {job.id: job for job in jobs if job.status is JobStatus.DONE}
        shown = [job for job in jobs if job.status not in SETTLED_STATUSES]
        shown += [done[job_id] for job_id in finished if job_id in done]
        return await with_progress(shown, store=self._store, torrent=self._torrent)

    def _add_shows(self, page: _Page, jobs: list[JobView], finished: dict[str, datetime]) -> None:
        """How many episodes a show still wants. That is from when it was last read,
        so what was fetched by hand since then is taken off."""
        for tmdb_id, looking_for in self._watchlist.looking_for().items():
            key = MediaType.SHOW, tmdb_id
            item = page.items.get(key)
            if item is None:
                continue
            fresh = [
                job
                for job in jobs
                if (job.media_type, job.tmdb_id) == key
                and not is_stuck(job)
                and (
                    job.status is not JobStatus.DONE
                    or looking_for is None
                    or finished[job.id] > looking_for.since
                )
            ]
            wanted = looking_for.episodes if looking_for else []
            missing = [e for e in wanted if not any(_brings(job, e) for job in fresh)]
            if missing:
                page.looking_for[key] = len(missing)

    def _add_movies(self, page: _Page) -> None:
        """Which movies a copy is looked for, and which have stopped."""
        flagged = {(a.media_type, a.tmdb_id) for a in page.attention}
        for key, item in page.items.items():
            if item.movie is None or level_of(item) is not FollowLevel.DOWNLOAD:
                continue
            stage = movie_stage(item.movie, self._watchlist.movie_jobs(item.tmdb_id), self._store)
            if stage is MovieStage.SEARCHING:
                page.looking_for[key] = 1
            elif stage is MovieStage.STOPPED and key not in flagged:
                page.attention.append(
                    AttentionItem(
                        id=f"movie-{item.tmdb_id}",
                        kind=AttentionKind.MOVIE_STOPPED,
                        media_type=item.media_type,
                        tmdb_id=item.tmdb_id,
                        title=item.title,
                        year=item.year,
                        added_by=item.added_by,
                    )
                )


def _stuck_item(page: _Page, job: JobView) -> AttentionItem:
    title, year = page.name((job.media_type, job.tmdb_id), job)
    return AttentionItem(
        id=f"job-{job.id}",
        kind=AttentionKind.STUCK_DOWNLOAD,
        media_type=job.media_type,
        tmdb_id=job.tmdb_id,
        title=title,
        year=year,
        season=job.season,
        episode=job.episode,
        job_id=job.id,
        cause=job.attention_cause,
        added_by=_added_by(job.added_by),
    )


def _still_counts(request: LimitRequest, items: dict[TitleKey, WatchlistItem]) -> bool:
    """The rest of a title is not waited for once it left the list, or is only
    there for news."""
    if not request.is_listed:
        return True
    item = items.get((request.media_type, request.tmdb_id))
    return item is not None and level_of(item) is FollowLevel.DOWNLOAD


def _over_limit_item(request: LimitRequest) -> AttentionItem:
    scope = "-".join(str(n) for n in (request.season, request.episode) if n is not None)
    return AttentionItem(
        id=f"limit-{request.media_type.value}-{request.tmdb_id}-{scope or 'all'}",
        kind=AttentionKind.OVER_LIMIT,
        media_type=request.media_type,
        tmdb_id=request.tmdb_id,
        title=request.title,
        year=str(request.year) if request.year else None,
        season=request.season,
        episode=request.episode,
        added_by=_added_by(request.owner_id),
        limit=request.reason,
        size_bytes=request.size_bytes,
    )


def _grouped(page: _Page, jobs: list[JobView], upcoming: UpcomingResponse) -> ComingUpPage:
    by_title: dict[CardKey, list[JobView]] = {}
    for job in jobs:
        by_title.setdefault(_card_key(job), []).append(job)
    for media_type, tmdb_id in page.looking_for:
        by_title.setdefault((media_type, tmdb_id, ""), [])

    downloading, waiting, ready = [], [], []
    for (media_type, tmdb_id, _), of_title in by_title.items():
        card = page.with_country(page.card((media_type, tmdb_id), of_title))
        states = {part.state for part in card.parts}
        if states & {PartState.DOWNLOADING, PartState.FINISHING}:
            downloading.append(card)
        elif card.looking_for or PartState.WAITING in states:
            waiting.append(card)
        else:
            ready.append(card)

    shown = {(c.media_type, c.tmdb_id) for c in downloading + waiting + ready}
    dated = [*upcoming.releases, *upcoming.in_cinemas, *upcoming.undated, *upcoming.ended]
    placed = shown | {(t.media_type, t.tmdb_id) for t in [*dated, *page.attention]}
    out_now = [
        FollowedTitle(
            tmdb_id=item.tmdb_id,
            media_type=item.media_type,
            title=item.title,
            year=item.year,
            poster_path=item.poster_path,
            level=level_of(item),
        )
        for key, item in page.items.items()
        if key not in placed
    ]
    problems = {(a.media_type, a.tmdb_id): a for a in reversed(page.attention)}
    not_out = _without(upcoming, shown)
    return ComingUpPage(
        delayed=[
            page.with_country(page.problem_card(a))
            for key, a in problems.items()
            if key not in shown
        ],
        attention=sorted(
            map(page.with_country, page.attention),
            key=lambda a: (a.title.casefold(), a.season or 0, a.episode or 0),
        ),
        downloading=downloading,
        waiting=waiting,
        ready=ready,
        out_now=out_now,
        not_out=not_out.model_copy(
            update={
                "releases": [page.with_country(title) for title in not_out.releases],
                "undated": [page.with_country(title) for title in not_out.undated],
                "ended": [page.with_country(title) for title in not_out.ended],
            }
        ),
    )

"""The Coming Up page: jobs, the list and its release dates, grouped by title.

A title is in the first group that applies: needs attention from whoever looks,
downloading, waiting, ready to watch, not out yet. See "Part 2" in
``docs/specs/title-status.md``."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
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
    GroupRun,
    JobProgress,
    MediaType,
    MissedPart,
    MovieStage,
    OptionsSearch,
    PartState,
    ShowOrigin,
    StuckGroup,
    StuckReason,
    TitleCounts,
    TitleDetail,
    UpcomingRelease,
    UpcomingResponse,
    WatchlistItem,
    WatchlistKind,
    shared_actions,
)

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.schemas.jobs import JobView
from medialab_orchestrator.services.deletion import SETTLED_STATUSES
from medialab_orchestrator.services.household import Household
from medialab_orchestrator.services.kept import Kept
from medialab_orchestrator.services.movies import movie_stage
from medialab_orchestrator.services.progress import AWAITING_DOWNLOAD, with_progress
from medialab_orchestrator.services.release_news import level_of
from medialab_orchestrator.services.releases import ReleaseReader
from medialab_orchestrator.services.spots import QUEUED_STATES, STALLED_AFTER_SECONDS
from medialab_orchestrator.store import JobStatus, JobStore, WatchlistStore
from medialab_orchestrator.store.limit_requests import LimitRequest, LimitRequestStore
from medialab_orchestrator.store.notifications import NotificationStore
from medialab_orchestrator.store.releases import TitleKey
from medialab_orchestrator.store.watchlist import (
    WHOLE_TITLE,
    EpisodeKeyTuple,
    LookingFor,
    Miss,
    WantedEpisode,
)
from medialab_orchestrator.store.wishes import Wish, WishStore

READY_FOR = timedelta(days=7)
# A download of a title that is not on the list brings no name or poster.
_LOOKUPS_PER_VISIT = 10
_LOOKUP_TIMEOUT_SECONDS = 3.0
_LOOKUP_RETRY = timedelta(minutes=10)
_ORIGIN_KEPT_FOR = timedelta(days=1)
_COMPLETE = 1.0
# Several open pages share one reading.
_KEPT_SECONDS = 3.0
_PLACING_CAUSES = frozenset({AttentionCause.RENAME, AttentionCause.SCAN})
"""Failures after the download itself was complete."""
_OF_A_CARD = frozenset(
    {AttentionKind.STUCK_DOWNLOAD, AttentionKind.OVER_LIMIT, AttentionKind.MOVIE_STOPPED}
)

CardKey = tuple[MediaType, int, str]
"""A download without a title is a card of its own, told apart by its job."""


_STUCK_REASONS = {
    AttentionCause.TORRENT_GONE: StuckReason.GONE,
    AttentionCause.DOWNLOAD_ERROR: StuckReason.DOWNLOAD_ERROR,
    AttentionCause.NOBODY_SHARES: StuckReason.NOBODY_SHARES,
    AttentionCause.RENAME: StuckReason.NOT_PLACED,
    AttentionCause.SCAN: StuckReason.NOT_SCANNED,
    AttentionCause.MAY_BE_WRONG: StuckReason.MAY_BE_WRONG,
}
_COUNTED_AS = {
    PartState.READY: "ready",
    PartState.DOWNLOADING: "downloading",
    PartState.FINISHING: "downloading",
    PartState.SLOW: "slow",
    PartState.WAITING: "starting",
}
"""The nearest to ready first: what several downloads bring counts once."""
_STATE_ORDER = list(_COUNTED_AS)


def _card_key(job: JobView) -> CardKey:
    return job.media_type, job.tmdb_id, "" if job.tmdb_id else job.id


def _item_key(item: AttentionItem) -> CardKey | None:
    """The card it belongs to; ``None`` for what is not about getting a title."""
    if item.kind not in _OF_A_CARD or item.media_type is None:
        return None
    return item.media_type, item.tmdb_id, "" if item.tmdb_id else item.job_id or ""


def stuck_reason(job: JobView) -> StuckReason:
    cause = job.attention_cause or AttentionCause.OTHER
    if cause is AttentionCause.NOBODY_SHARES and job.progress and job.progress.progress:
        return StuckReason.STOPPED_PARTWAY
    if cause is AttentionCause.OTHER and job.torrent_hash is None:
        return StuckReason.NOT_STARTED
    return _STUCK_REASONS.get(cause, StuckReason.OTHER)


def groups_of(items: Iterable[AttentionItem]) -> list[StuckGroup]:
    """By reason, those that somebody can do something about first."""
    by_reason: dict[StuckReason, list[AttentionItem]] = {}
    for item in items:
        by_reason.setdefault(item.reason or StuckReason.OTHER, []).append(item)
    groups = [
        StuckGroup(reason=reason, items=found, actions=shared_actions(found))
        for reason, found in by_reason.items()
    ]
    return sorted(groups, key=lambda g: (not any(i.actions for i in g.items), -len(g.items)))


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
    if job.progress is None:
        return PartState.DOWNLOADING
    if job.progress.state in QUEUED_STATES:
        return PartState.WAITING
    idle = job.progress.idle_seconds
    if idle is not None and idle >= STALLED_AFTER_SECONDS:
        return PartState.SLOW
    return PartState.DOWNLOADING


def _brings(job: JobView | AttentionItem, wanted: WantedEpisode) -> bool:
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
    """As it was read for everyone. What depends on who looks is filled in for
    each visit by ``page_for``."""

    others: list[ComingUpCard] = []
    """Of titles on the list with nothing going on."""
    stuck_episodes: list[set[str]] = []
    """For each episode that is stuck, the ids of the attention items about it."""


@dataclass(frozen=True)
class GoingOn:
    """By title, what is carried out behind the page and this person may hear about."""

    runs: Mapping[TitleKey, GroupRun] = field(default_factory=dict)
    searches: Mapping[TitleKey, OptionsSearch] = field(default_factory=dict)


class _Viewer:
    """The cards as one person sees them."""

    def __init__(
        self,
        page: ComingUpPage,
        household: Household,
        attention: list[AttentionItem],
        going_on: GoingOn,
    ) -> None:
        self._going_on = going_on
        self._names = household.names()
        self._episodes = page.stuck_episodes
        self._items: dict[CardKey, list[AttentionItem]] = {}
        for item in attention:
            key = _item_key(item)
            if key is not None:
                self._items.setdefault(key, []).append(item)

    def name[T: (ComingUpCard, FollowedTitle)](self, entry: T) -> T:
        if entry.added_by is None:
            return entry
        return entry.model_copy(update={"added_by": self._names.get(entry.added_by.id)})

    def card(self, card: ComingUpCard) -> ComingUpCard:
        items = self._items.get(_key_of(card), [])
        ids = {item.id for item in items if item.actions}
        theirs = sum(1 for about in self._episodes if about & ids)
        counts = card.counts.model_copy(
            update={"needs_you": theirs, "with_admin": card.counts.with_admin - theirs}
        )
        title = card.media_type, card.tmdb_id
        return self.name(card).model_copy(
            update={
                "counts": counts,
                "groups": groups_of(items),
                "run": self._going_on.runs.get(title),
                "search": self._going_on.searches.get(title),
            }
        )


def _key_of(card: ComingUpCard) -> CardKey:
    return card.media_type, card.tmdb_id, "" if card.tmdb_id else card.job_id or ""


def _needs_them(card: ComingUpCard) -> bool:
    return any(item.actions for group in card.groups for item in group.items)


def page_for(
    page: ComingUpPage, household: Household, attention: list[AttentionItem], going_on: GoingOn
) -> ComingUpResponse:
    """The page as one person sees it, with the items that are for them."""
    viewer = _Viewer(page, household, attention, going_on)
    seen = {
        name: [viewer.card(card) for card in cards]
        for name, cards in (
            ("downloading", page.downloading),
            ("waiting", page.waiting),
            ("ready", page.ready),
        )
    }
    shown = {(card.media_type, card.tmdb_id) for cards in seen.values() for card in cards}
    needs_you = [card for cards in seen.values() for card in cards if _needs_them(card)]
    return ComingUpResponse(
        attention=attention,
        needs_you=sorted(needs_you, key=lambda card: card.title.casefold()),
        **{name: [c for c in cards if not _needs_them(c)] for name, cards in seen.items()},
        out_now=[viewer.name(title) for title in page.out_now],
        not_out=_each(page.not_out, viewer.name),
        other_runs=[run for title, run in going_on.runs.items() if title not in shown],
    )


def status_for(
    page: ComingUpPage,
    household: Household,
    attention: list[AttentionItem],
    media_type: MediaType,
    tmdb_id: int,
    going_on: GoingOn,
) -> ComingUpCard | None:
    """One title as this person sees it; ``None`` when nothing is known of it."""
    cards = [*page.downloading, *page.waiting, *page.ready, *page.others]
    found = next((c for c in cards if (c.media_type, c.tmdb_id) == (media_type, tmdb_id)), None)
    return _Viewer(page, household, attention, going_on).card(found) if found else None


def _each(
    upcoming: UpcomingResponse, change: Callable[[FollowedTitle], FollowedTitle]
) -> UpcomingResponse:
    return upcoming.model_copy(
        update={
            name: [change(title) for title in getattr(upcoming, name)]
            for name in ("releases", "in_cinemas", "undated", "ended")
        }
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
    looking_for: dict[TitleKey, list[WantedEpisode]] = field(default_factory=dict)
    """Wanted now; one entry for a movie."""
    shows: dict[TitleKey, LookingFor] = field(default_factory=dict)
    """What a show was found to have and want when it was last read."""
    misses: dict[TitleKey, dict[EpisodeKeyTuple, Miss]] = field(default_factory=dict)
    finished: dict[str, datetime] = field(default_factory=dict)
    """When each of the latest finished downloads was."""
    stuck_episodes: list[set[str]] = field(default_factory=list)
    countries: dict[TitleKey, str | None] = field(default_factory=dict)
    """Of shows that share their name with another."""
    attention: list[AttentionItem] = field(default_factory=list)
    wishes: dict[TitleKey, list[Wish]] = field(default_factory=dict)
    """Seasons and episodes that were asked for by themselves."""

    def with_country[T: (AttentionItem, ComingUpCard, FollowedTitle)](self, entry: T) -> T:
        country = (
            self.countries.get((entry.media_type, entry.tmdb_id)) if entry.media_type else None
        )
        return entry.model_copy(update={"country": country}) if country else entry

    def name(self, key: TitleKey, job: JobView | None = None) -> tuple[str, str | None]:
        known = self.items.get(key) or self.details.get(key)
        if known is not None:
            return known.title, known.year
        if job is None and key in self.wishes:
            wish = self.wishes[key][0]
            return wish.title, str(wish.year) if wish.year else None
        if job is None:
            asked = next(a for a in self.attention if (a.media_type, a.tmdb_id) == key)
            return asked.title, asked.year
        year = str(job.resolved_year) if job.resolved_year else None
        return job.resolved_title or job.release_name, year

    def owner(self, key: TitleKey) -> AddedBy | None:
        item = self.items.get(key)
        return item.added_by if item else None

    def asker_of(self, key: TitleKey) -> AddedBy | None:
        """Of a title that nothing was sent for yet."""
        if key in self.wishes:
            return _added_by(self.wishes[key][0].owner_id)
        mine = (a for a in self.attention if (a.media_type, a.tmdb_id) == key)
        return next((a.added_by for a in mine), None)

    def marks(self, key: TitleKey) -> dict[str, Any]:
        """What a card says about a problem with its title."""
        kinds = {a.kind for a in self.attention if (a.media_type, a.tmdb_id) == key}
        return {
            "waits_for_admin": AttentionKind.OVER_LIMIT in kinds,
            "is_delayed": bool(kinds - {AttentionKind.OVER_LIMIT}),
        }

    def missed(self, key: TitleKey, wanted: list[WantedEpisode]) -> list[MissedPart]:
        """What of it was searched for in vain."""
        misses, is_movie = self.misses.get(key, {}), key[0] is MediaType.MOVIE
        return [
            MissedPart(
                season=None if is_movie else episode.season,
                episode=None if is_movie else episode.episode,
                reason=miss.reason,
                searched_at=miss.searched_at,
            )
            for episode in wanted
            if (miss := misses.get((episode.season, episode.episode))) is not None
        ]

    def count(self, key: TitleKey, jobs: list[JobView]) -> tuple[TitleCounts, list[WantedEpisode]]:
        """Each episode once: as it is when it is there, else as the download that
        is nearest to ready, else as what is wanted. With what of that is left."""
        show, is_movie = self.shows.get(key), key[0] is MediaType.MOVIE
        counted: Counter[str] = Counter()
        wanted = self.looking_for.get(key, [])
        there = set(show.ready) if show else set()
        states = {job.id: _STATE_ORDER.index(part_state(job)) for job in jobs if not is_stuck(job)}
        bringing: set[str] = set()
        left: list[WantedEpisode] = []

        def count_job(found: list[JobView]) -> None:
            moving = [states[job.id] for job in found if job.id in states]
            if moving:
                counted[_COUNTED_AS[_STATE_ORDER[min(moving)]]] += 1
            else:
                count_stuck({f"job-{job.id}" for job in found})

        def count_stuck(items: set[str]) -> None:
            counted["with_admin"] += 1
            self.stuck_episodes.append(items)

        # What was read before the counts were kept has only what is wanted.
        episodes = list(dict.fromkeys([*(show.asked or []), *show.episodes])) if show else []
        for episode in episodes:
            found = [job for job in jobs if _brings(job, episode)]
            bringing.update(job.id for job in found)
            if episode in wanted:
                # A finished download did not bring it, or it would not be wanted.
                found = [job for job in found if job.status is not JobStatus.DONE]
            if (episode.season, episode.episode) in there:
                counted["ready"] += 1
            elif found:
                count_job(found)
            elif episode in wanted:
                left.append(episode)
            else:
                counted["gone"] += 1
        rest: dict[tuple[int | None, int | None], list[JobView]] = {}
        for job in jobs:
            if job.id not in bringing:
                rest.setdefault((job.season, job.episode), []).append(job)
        for found in rest.values():
            count_job(found)
        if is_movie and not counted:
            left = list(wanted)
        about = [item for item in self.attention if (item.media_type, item.tmdb_id) == key]
        for item in about:
            if item.kind is AttentionKind.MOVIE_STOPPED:
                count_stuck({item.id})
        over = [item for item in about if item.kind is AttentionKind.OVER_LIMIT]
        # Of a listed title what has no season is the rest of it, else one download.
        rest_ids = {item.id for item in over if item.season is None and key in self.items}
        single = [item for item in over if item.id not in rest_ids]
        for item in single:
            # What is counted above is there or on its way, and this a better copy.
            if not any(_brings(item, episode) for episode in episodes):
                count_stuck({item.id})
        for episode in list(left):
            if ids := {item.id for item in single if _brings(item, episode)}:
                count_stuck(ids | rest_ids)
                left.remove(episode)
        missed = {(m.season or 0, m.episode or 0) for m in self.missed(key, left)}
        unsearched = [e for e in left if (e.season, e.episode) not in missed]
        counted["not_found"] = len(missed)
        if rest_ids:
            for _ in unsearched:
                count_stuck(rest_ids)
        else:
            counted["looking_for"] = len(unsearched)
        total = counted.total() if show and show.asked is not None else None
        return TitleCounts(asked=total, **counted), wanted if is_movie else left

    def card(self, key: TitleKey, jobs: list[JobView]) -> ComingUpCard:
        title, year = self.name(key, jobs[0] if jobs else None)
        counts, wanted = self.count(key, jobs)
        item, known = self.items.get(key), self.items.get(key) or self.details.get(key)
        return ComingUpCard(
            media_type=key[0],
            tmdb_id=key[1],
            title=title,
            year=year,
            poster_path=known.poster_path if known else None,
            level=level_of(item) if item else None,
            in_cinemas=key in self.in_cinemas,
            job_id=None if key[1] else jobs[0].id,
            parts=parts_of(job for job in jobs if not is_stuck(job)),
            counts=counts,
            looking_for=len(wanted),
            not_found=self.missed(key, wanted),
            next_release=self.next_release.get(key),
            added_by=self.owner(key)
            or next((_added_by(j.added_by) for j in jobs), None)
            or self.asker_of(key),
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
        self._last_progress: dict[str, JobProgress] = {}
        self._limit_requests = LimitRequestStore(store)
        self._wishes = WishStore(store)
        self._watchlist = watchlist
        self._notifications = notifications
        self._releases = releases
        self._torrent = torrent_client
        self._details = _LookUps[TitleDetail]("details")
        self._origins = _LookUps[ShowOrigin]("origin", kept_for=_ORIGIN_KEPT_FOR)
        self._kept = Kept("Coming Up", self.read, fresh_for=_KEPT_SECONDS)

    async def current(self) -> ComingUpPage:
        """The page as it was read within the last seconds, or now."""
        return await self._kept.current()

    def forget(self) -> None:
        """Something was changed: the next visit reads it."""
        self._kept.forget()

    async def read(self) -> ComingUpPage:
        finished = self._notifications.ready_jobs(datetime.now(UTC) - READY_FOR)
        jobs = await self._jobs(finished)
        items = {
            (item.media_type, item.tmdb_id): item
            for item in self._watchlist.list(kind=WatchlistKind.FOLLOWING)
        }
        over_limit = [r for r in self._limit_requests.all() if _still_counts(r, items)]
        wishes: dict[TitleKey, list[Wish]] = {}
        for wish in self._wishes.all():
            wishes.setdefault((MediaType.SHOW, wish.tmdb_id), []).append(wish)
        asked = {(r.media_type, r.tmdb_id) for r in over_limit} | set(wishes)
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
            misses=self._watchlist.misses(),
            finished=finished,
            countries={key: origin.country for key, origin in self._origins.known.items()},
            wishes=wishes,
        )
        page.attention = [_stuck_item(page, job) for job in jobs if is_stuck(job)]
        page.attention += [_over_limit_item(request) for request in over_limit]
        self._add_shows(page, jobs, finished)
        self._add_movies(page)
        _add_wishes(page, jobs, finished)
        return _grouped(page, jobs, upcoming)

    async def _jobs(self, finished: Iterable[str]) -> list[JobView]:
        """The unfinished ones, then what finished in the last days, newest first."""
        jobs = self._store.list_jobs()
        done = {job.id: job for job in jobs if job.status is JobStatus.DONE}
        shown = [job for job in jobs if job.status not in SETTLED_STATUSES]
        shown += [done[job_id] for job_id in finished if job_id in done]
        return await with_progress(
            shown,
            store=self._store,
            torrent=self._torrent,
            with_stuck=True,
            last=self._last_progress,
        )

    def _add_shows(self, page: _Page, jobs: list[JobView], finished: dict[str, datetime]) -> None:
        """How many episodes a show still wants. That is from when it was last read,
        so what was fetched by hand since then is taken off."""
        for tmdb_id, looking_for in self._watchlist.looking_for().items():
            key = MediaType.SHOW, tmdb_id
            item = page.items.get(key)
            if item is None:
                continue
            if looking_for is not None:
                page.shows[key] = looking_for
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
                page.looking_for[key] = missing

    def _add_movies(self, page: _Page) -> None:
        """Which movies a copy is looked for, and which have stopped."""
        flagged = {(a.media_type, a.tmdb_id) for a in page.attention}
        for key, item in page.items.items():
            if item.movie is None or level_of(item) is not FollowLevel.DOWNLOAD:
                continue
            stage = movie_stage(item.movie, self._watchlist.movie_jobs(item.tmdb_id), self._store)
            if stage is MovieStage.SEARCHING:
                page.looking_for[key] = [WantedEpisode(*WHOLE_TITLE, 0)]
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
                        reason=StuckReason.MOVIE_STOPPED,
                    )
                )


def _add_wishes(page: _Page, jobs: list[JobView], finished: dict[str, datetime]) -> None:
    """Counted with what the show is looked for, each episode once."""
    for key, wishes in page.wishes.items():
        show = page.shows.get(key) or LookingFor(datetime.now(UTC), [])
        wanted = {(e.season, e.episode) for e in show.episodes}
        asked = {(e.season, e.episode) for e in show.asked or []}
        searched = {(e.season, e.episode) for e in page.looking_for.get(key, [])}
        of_show = [j for j in jobs if (j.media_type, j.tmdb_id) == key and not is_stuck(j)]
        missing = []
        for wish in wishes:
            # A whole season is looked for only until it is there or becomes its episodes.
            own = WantedEpisode(wish.season, wish.episode or 0, wish.season)
            # A release can count the seasons otherwise, which the list knows.
            listed = [*show.episodes, *(show.asked or [])]
            episode = next((e for e in listed if e[:2] == own[:2]), own)
            if wish.reason is not None:
                misses = page.misses.setdefault(key, {})
                misses[wish.season, wish.episode or 0] = Miss(
                    wish.reason, wish.searched_at or wish.asked_at
                )
            if episode[:2] not in wanted:
                show = show._replace(episodes=[*show.episodes, episode])
            if show.asked is not None and episode[:2] not in asked:
                show = show._replace(asked=[*show.asked, episode])
            # What came in before it was asked for did not bring it.
            if episode[:2] not in searched and not any(
                _brings(job, episode)
                for job in of_show
                if job.status is not JobStatus.DONE or finished[job.id] > wish.asked_at
            ):
                missing.append(episode)
        page.shows[key] = show
        if missing:
            page.looking_for[key] = [*page.looking_for.get(key, []), *missing]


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
        reason=stuck_reason(job),
        progress=job.progress.progress if job.progress else None,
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
        reason=StuckReason.OVER_LIMIT,
        size_bytes=request.size_bytes,
    )


def _titles_of(attention: list[AttentionItem]) -> list[TitleKey]:
    return [(item.media_type, item.tmdb_id) for item in attention if item.media_type]


def _is_waited_for(card: ComingUpCard) -> bool:
    """More of it is wanted, or something keeps it from coming."""
    return bool(card.looking_for) or card.is_delayed or card.waits_for_admin


def _grouped(page: _Page, jobs: list[JobView], upcoming: UpcomingResponse) -> ComingUpPage:
    by_title: dict[CardKey, list[JobView]] = {}
    for job in jobs:
        by_title.setdefault(_card_key(job), []).append(job)
    for media_type, tmdb_id in [*page.looking_for, *_titles_of(page.attention)]:
        if tmdb_id:
            by_title.setdefault((media_type, tmdb_id, ""), [])

    downloading, waiting, ready = [], [], []
    for (media_type, tmdb_id, _), of_title in by_title.items():
        card = page.with_country(page.card((media_type, tmdb_id), of_title))
        states = {part.state for part in card.parts}
        if states & {PartState.DOWNLOADING, PartState.FINISHING}:
            downloading.append(card)
        elif states <= {PartState.READY} and not _is_waited_for(card):
            ready.append(card)
        else:
            waiting.append(card)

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
    others = [page.with_country(page.card(key, [])) for key in page.items if key not in shown]

    def dressed(title: FollowedTitle) -> FollowedTitle:
        owner = page.owner((title.media_type, title.tmdb_id))
        return page.with_country(title).model_copy(update={"added_by": owner})

    return ComingUpPage(
        attention=sorted(
            map(page.with_country, page.attention),
            key=lambda a: (a.title.casefold(), a.season or 0, a.episode or 0),
        ),
        downloading=downloading,
        waiting=waiting,
        ready=ready,
        out_now=[dressed(title) for title in out_now],
        not_out=_each(_without(upcoming, shown), dressed),
        others=others,
        stuck_episodes=page.stuck_episodes,
    )

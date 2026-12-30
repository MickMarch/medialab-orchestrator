"""Reads the release dates of everything followed once a day, and lists the
ones ahead. See ``docs/specs/following.md``."""

import asyncio
from dataclasses import replace
from datetime import date, datetime

from medialab_contracts import (
    EndedTitle,
    FollowedTitle,
    MediaType,
    MovieAvailability,
    MovieInCinemas,
    MovieReleaseState,
    ReleaseKind,
    SeriesEpisodesResponse,
    TitleEnding,
    UndatedTitle,
    UpcomingRelease,
    UpcomingResponse,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.movies import first_day_at_home, release_state
from medialab_orchestrator.services.release_news import Release, level_of
from medialab_orchestrator.store import WatchlistStore
from medialab_orchestrator.store.releases import (
    Awaited,
    KnownTitle,
    Reading,
    ReleaseStore,
    TitleKey,
)

RECHECK_SECONDS = 1800.0
# The daily reading sends messages, so it waits for the morning.
DAILY_READING_HOUR = 9
# TMDB's words for a show that is over.
_ENDINGS = {"Canceled": TitleEnding.CANCELLED, "Ended": TitleEnding.ENDED}
_FIRST_EPISODE = 1


def local_now() -> datetime:
    """The clock at home (``TZ``)."""
    return datetime.now().astimezone()


def movie_releases(availability: MovieAvailability) -> list[Release]:
    days = (
        (ReleaseKind.CINEMA, availability.cinema_date),
        (ReleaseKind.HOME, availability.home_date),
    )
    return [Release(kind=kind, day=day) for kind, day in days if day is not None]


def show_releases(show: SeriesEpisodesResponse, today: date) -> list[Release]:
    """When each season starts, and the episodes still to come."""
    first = {e.season: e.air_date for e in show.episodes if e.episode == _FIRST_EPISODE}
    starts = {s.season: first.get(s.season) or s.air_date for s in show.seasons} | {
        season: day for season, day in first.items() if day is not None
    }
    return [
        Release(kind=ReleaseKind.SEASON_START, day=day, season=season)
        for season, day in sorted(starts.items())
        if day is not None
    ] + [
        Release(kind=ReleaseKind.EPISODE, day=e.air_date, season=e.season, episode=e.episode)
        for e in show.episodes
        if e.air_date is not None and e.air_date >= today
    ]


def last_season_of(show: SeriesEpisodesResponse) -> int:
    """The highest season TMDB lists, with or without a date; 0 for none."""
    return max([s.season for s in show.seasons] + [e.season for e in show.episodes], default=0)


def awaited_of(show: SeriesEpisodesResponse) -> Awaited:
    """What comes after the last date TMDB has: the rest of that season, else the
    next one it lists. Shown once every date has passed, so all count as past."""
    dated = [(e.season, e.episode) for e in show.episodes if e.air_date is not None]
    last_on = max((e.air_date for e in show.episodes if e.air_date is not None), default=None)
    current = max(
        [season for season, _ in dated]
        + [s.season for s in show.seasons if s.air_date is not None],
        default=0,
    )
    last_number = max((number for season, number in dated if season == current), default=None)
    has_rest = last_number is None or any(
        e.season == current and e.episode > last_number for e in show.episodes
    )
    if current and has_rest:
        return Awaited(season=current, is_rest=True, last_episode_on=last_on)
    listed = {s.season for s in show.seasons} | {e.season for e in show.episodes}
    following = min((season for season in listed if season > current), default=None)
    return Awaited(season=following, last_episode_on=last_on)


def _key(item: WatchlistItem) -> TitleKey:
    return item.media_type, item.tmdb_id


class ReleaseReader:
    def __init__(
        self,
        *,
        store: ReleaseStore,
        watchlist: WatchlistStore,
        torrent_client: TorrentDownloaderClient,
    ) -> None:
        self._store = store
        self._watchlist = watchlist
        self._torrent = torrent_client
        self._woken: asyncio.Event | None = None

    def wake(self) -> None:
        """Read the titles that were just followed."""
        if self._woken is not None:
            self._woken.set()

    async def run(self) -> None:
        self._woken = woken = asyncio.Event()
        while True:
            try:
                await self.tick()
            except Exception as exc:  # the next round tries again
                app_logger.warning("Release dates not read: %s", exc)
            try:
                await asyncio.wait_for(woken.wait(), RECHECK_SECONDS)
            except TimeoutError:
                continue
            woken.clear()

    async def tick(self) -> None:
        """Read what is due and store it in one step, so its news is one
        message. A title that could not be read is due again next round.

        A reading of an older version is completed at once, which is no news."""
        now = local_now()
        today = now.date()
        followed = self._watchlist.list(kind=WatchlistKind.FOLLOWING)
        known = self._store.known()
        self._store.forget(sorted(set(known) - {_key(item) for item in followed}))
        readings = []
        for item in followed:
            before = known.get(_key(item))
            is_due = before is None or (before.read_on != today and now.hour >= DAILY_READING_HOUR)
            if not is_due and before is not None and before.is_complete:
                continue
            try:
                reading = await self._read(item, today)
                if is_due:
                    readings.append(reading)
                else:
                    self._store.complete(reading)
            except Exception as exc:  # one bad title must not stop the others
                app_logger.warning("Release dates of %s not read: %s", item.title, exc)
        if readings:
            # Someone may have stopped following, or changed the level, meanwhile.
            current = {
                _key(item): item for item in self._watchlist.list(kind=WatchlistKind.FOLLOWING)
            }
            self._store.record(
                [
                    replace(r, item=current[_key(r.item)])
                    for r in readings
                    if _key(r.item) in current
                ],
                today=today,
                detail=config.media_notice_detail,
            )

    async def _read(self, item: WatchlistItem, today: date) -> Reading:
        if item.media_type is MediaType.MOVIE:
            try:
                availability = await self._torrent.movie_availability(item.tmdb_id)
            except AppException as exc:
                if exc.code is not ErrorCode.TMDB_NOT_FOUND:
                    raise
                availability = MovieAvailability()
            if availability.is_cancelled:
                # Its dates no longer count.
                return Reading(item, [], TitleEnding.CANCELLED)
            first = first_day_at_home(availability, int(config.movie_home_fallback_days))
            return Reading(
                item,
                movie_releases(availability),
                out_since=first if first is not None and first <= today else None,
            )
        show = await self._torrent.series_episodes(item.tmdb_id)
        return Reading(
            item,
            show_releases(show, today),
            _ENDINGS.get(show.status),
            awaited=awaited_of(show),
            last_season=last_season_of(show),
        )

    def with_release(self, items: list[WatchlistItem]) -> list[WatchlistItem]:
        """Each movie with whether it is in cinemas or out at home."""
        known = self._store.known()
        return [
            item
            if item.movie is None
            else item.model_copy(
                update={
                    "movie": item.movie.model_copy(
                        update={"release": _movie_state(item, known.get(_key(item)))}
                    )
                }
            )
            for item in items
        ]

    def upcoming(self) -> UpcomingResponse:
        """What is in cinemas, and the dates ahead: both of a movie, the starts of
        a show's seasons and its next episode. What was cancelled or has ended is
        listed as such; a movie that is out is not listed."""
        today = local_now().date()
        known = self._store.known()
        releases: list[UpcomingRelease] = []
        in_cinemas: list[MovieInCinemas] = []
        undated: list[UndatedTitle] = []
        ended: list[EndedTitle] = []
        for item in self._watchlist.list(kind=WatchlistKind.FOLLOWING):
            reading = known.get(_key(item))
            state = _movie_state(item, reading)
            title = FollowedTitle(
                tmdb_id=item.tmdb_id,
                media_type=item.media_type,
                title=item.title,
                year=item.year,
                poster_path=item.poster_path,
                level=level_of(item),
                in_cinemas=state is not None and state.in_cinemas,
            )
            is_playing = state is not None and state.in_cinemas
            if state is not None and is_playing:
                in_cinemas.append(MovieInCinemas(**title.model_dump(), home_date=state.home_date))
            ahead = _ahead(reading, today) if reading is not None else []
            releases += [
                UpcomingRelease(
                    **title.model_dump(),
                    kind=release.kind,
                    day=release.day,
                    season=release.season,
                    episode=release.episode,
                )
                for release in ahead
                if not (is_playing and release.kind is ReleaseKind.CINEMA)
            ]
            if ahead or is_playing:
                continue
            if reading is not None and reading.ending is not None:
                ended.append(EndedTitle(**title.model_dump(), ending=reading.ending))
            elif state is None or not state.out_at_home:
                awaited = reading.awaited if reading is not None else Awaited()
                undated.append(
                    UndatedTitle(
                        **title.model_dump(),
                        is_read=reading is not None and reading.is_complete,
                        awaited_season=awaited.season,
                        is_rest_of_season=awaited.is_rest,
                        last_episode_on=awaited.last_episode_on,
                    )
                )
        return UpcomingResponse(
            releases=sorted(releases, key=lambda r: (r.day, r.title.casefold())),
            in_cinemas=sorted(
                in_cinemas, key=lambda m: (m.home_date or date.max, m.title.casefold())
            ),
            undated=sorted(undated, key=lambda t: (t.awaited_season is None, t.title.casefold())),
            ended=sorted(
                ended, key=lambda t: (t.ending is not TitleEnding.CANCELLED, t.title.casefold())
            ),
            read_at=max((reading.read_at for reading in known.values()), default=None),
        )


def _ahead(reading: KnownTitle, today: date) -> list[Release]:
    listed = [r for r in reading.releases.values() if r.is_listed and r.day >= today]
    dated = [r for r in listed if r.kind is not ReleaseKind.EPISODE]
    starts = {(r.season, r.day) for r in dated}
    episodes = sorted(
        (r for r in listed if r.kind is ReleaseKind.EPISODE),
        key=lambda r: (r.day, r.season or 0, r.episode or 0),
    )
    # The first episode of a season is its start.
    if episodes and (episodes[0].season, episodes[0].day) not in starts:
        return [episodes[0], *dated]
    return list(dated)


def _movie_state(item: WatchlistItem, reading: KnownTitle | None) -> MovieReleaseState | None:
    if item.media_type is not MediaType.MOVIE or reading is None:
        return None
    days = {r.kind: r.day for r in reading.releases.values() if r.is_listed}
    return release_state(
        MovieAvailability(
            cinema_date=days.get(ReleaseKind.CINEMA), home_date=days.get(ReleaseKind.HOME)
        ),
        today=local_now().date(),
    )

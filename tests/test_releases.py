"""Release dates of followed titles: the daily reading, its news, the list ahead."""

from datetime import date, datetime, timedelta

import pytest
from medialab_contracts import (
    Episode,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    LibraryTmdbIdsResponse,
    MediaType,
    MovieAvailability,
    MovieFollowRequest,
    NoticeDetail,
    ReleaseKind,
    Season,
    SeriesEpisodesResponse,
    TitleEnding,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import releases as service
from medialab_orchestrator.services.releases import DAILY_READING_HOUR
from medialab_orchestrator.store.releases import ReleaseStore

MICK = "100000000000000001"
DUNE, SILO = 438631, 125988
DAY = date(2027, 3, 1)
UPCOMING = "/api/v1/watchlist/upcoming"


@pytest.fixture(autouse=True)
def _full(mocker) -> None:
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)


@pytest.fixture(autouse=True)
def _person(bot_people, notices) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    with notices._jobs.transaction() as cur:
        cur.execute("DELETE FROM notice_message")


@pytest.fixture
def clock(mocker):
    """Sets the time at home."""
    now = mocker.patch.object(service, "local_now")

    def at(day: date, hour: int = DAILY_READING_HOUR) -> None:
        now.return_value = datetime(day.year, day.month, day.day, hour)

    at(DAY)
    return at


@pytest.fixture
def world(context, watchlist, torrent_client, notices, clock):
    return World(context, watchlist, torrent_client, notices, clock)


class World:
    def __init__(self, context, watchlist, torrent, notices, clock) -> None:
        self.reader, self.watchlist, self.torrent = context.releases, watchlist, torrent
        self.notices, self.clock = notices, clock
        self.day = DAY

    def movie(self, level=FollowLevel.DOWNLOAD, tmdb_id=DUNE, title="Dune", **days) -> None:
        self.watchlist.add(MediaType.MOVIE, tmdb_id, WatchlistAddRequest(title=title))
        self.watchlist.follow_movie(tmdb_id, MovieFollowRequest(level=level))
        self.dates(**days)

    def dates(self, cinema: date | None = None, home: date | None = None) -> None:
        self.torrent.movie_availability.return_value = MovieAvailability(
            cinema_date=cinema, home_date=home
        )

    def show(self, *episodes: tuple[int, int, date], level=FollowLevel.DOWNLOAD) -> None:
        self.watchlist.add(MediaType.SHOW, SILO, WatchlistAddRequest(title="Silo"))
        start = FollowStart(mode=FollowStartMode.NEW_ONLY)
        self.watchlist.follow(SILO, FollowRequest(start=start, level=level))
        self.episodes(*episodes)

    def episodes(self, *episodes: tuple[int, int, date], status: str = "Returning Series") -> None:
        self.torrent.series_episodes.return_value = SeriesEpisodesResponse(
            tmdb_id=SILO,
            seasons=[Season(season=season) for season in sorted({e[0] for e in episodes})],
            episodes=[Episode(season=s, episode=e, air_date=day) for s, e, day in episodes],
            status=status,
        )

    async def next_day(self, days: int = 1) -> list[str]:
        """Read again that much later; the messages it leads to."""
        self.day += timedelta(days=days)
        self.clock(self.day)
        return await self.read()

    async def read(self) -> list[str]:
        await self.reader.tick()
        return [notice.content for notice in self.notices.hand_out(NoticeDetail.FULL)]


def on(month: int, day: int, year: int = 2027) -> date:
    return date(year, month, day)


# --- news ---


async def test_the_first_reading_says_nothing(world):
    world.movie(FollowLevel.UPDATES, cinema=on(1, 5), home=on(2, 1))
    world.show((4, 1, on(5, 14)))
    assert await world.read() == []


@pytest.mark.parametrize(
    ("days", "text"),
    [
        ({"cinema": on(5, 26)}, "Dune is in cinemas from 26 May."),
        ({"home": on(1, 4, 2028)}, "Dune is out at home from 4 January 2028."),
    ],
)
async def test_a_first_date_is_told_once(world, days, text):
    world.movie()
    await world.read()
    world.dates(**days)
    assert await world.next_day() == [text]
    [notice] = world.notices.hand_out(NoticeDetail.FULL)
    assert await world.next_day() == [notice.content]


async def test_a_new_season_is_told_and_its_episodes_are_not(world):
    world.show((3, 1, on(1, 1)), (3, 9, on(3, 9)))
    await world.read()
    world.episodes((3, 1, on(1, 1)), (3, 9, on(3, 10)), (4, 1, on(5, 14)), (4, 2, on(5, 21)))
    assert await world.next_day() == ["Silo: season 4 starts 14 May."]


@pytest.mark.parametrize("vanished_first", [False, True])
async def test_a_moved_date_is_told_also_after_it_was_gone(world, vanished_first):
    world.movie(cinema=on(5, 26))
    await world.read()
    if vanished_first:
        world.dates()
        assert await world.next_day() == []
        assert world.reader.upcoming().releases == []
    world.dates(cinema=on(6, 2))
    assert await world.next_day() == ["Dune moved from 26 May to 2 June (cinema)."]


async def test_a_moved_season(world):
    world.show((4, 1, on(5, 14)))
    await world.read()
    world.episodes((4, 1, on(5, 20)))
    assert await world.next_day() == ["Silo: season 4 moved from 14 May to 20 May."]


@pytest.mark.parametrize(
    ("level", "told"),
    [
        (FollowLevel.UPDATES, ["Dune is out at home.\nSilo: season 4 starts today, 3 March."]),
        (FollowLevel.DOWNLOAD, []),
    ],
)
async def test_what_comes_out_is_told_only_to_updates(world, level, told):
    world.movie(level, home=on(3, 3))
    world.show((4, 1, on(3, 3)), level=level)
    assert await world.read() == []
    assert await world.next_day() == []
    messages = await world.next_day()
    assert [sorted(m.split("\n")) for m in messages] == [sorted(t.split("\n")) for t in told]
    before = len(messages)
    assert len(await world.next_day()) == before


async def test_out_is_told_after_the_service_was_off_for_days(world):
    world.show((4, 1, on(3, 3)), level=FollowLevel.UPDATES)
    await world.read()
    assert await world.next_day(5) == ["Silo: season 4 has started."]


@pytest.mark.parametrize("gone", ["vanished", "cancelled"])
async def test_a_movie_whose_date_was_gone_on_the_day_is_still_told_once(world, gone):
    world.movie(FollowLevel.UPDATES, home=on(3, 3))
    await world.read()
    world.torrent.movie_availability.return_value = MovieAvailability(
        is_cancelled=gone == "cancelled"
    )
    before = await world.next_day(3)
    world.dates(home=on(3, 3))
    told = await world.next_day()
    assert told == [*before, "Dune is out at home."]
    world.dates()
    await world.next_day()
    world.dates(home=on(3, 3))
    assert await world.next_day() == told


async def test_a_season_whose_date_was_gone_on_the_day_is_still_told_once(world):
    world.show((4, 1, on(3, 3)), level=FollowLevel.UPDATES)
    await world.read()
    world.episodes()
    assert await world.next_day(3) == []
    for _ in range(2):
        world.episodes((4, 1, on(3, 3)))
        assert await world.next_day() == ["Silo: season 4 has started."]
        world.episodes()
        await world.next_day()


async def test_a_movie_without_a_home_date_is_told_when_it_counts_as_out(world, mocker):
    mocker.patch.object(config, "movie_home_fallback_days", 30)
    world.movie(FollowLevel.UPDATES, cinema=on(2, 1))
    await world.read()
    assert await world.next_day() == []
    assert await world.next_day() == ["Dune is out at home."]
    assert world.reader.upcoming().undated == []


async def test_a_release_that_is_postponed_is_told_again(world):
    world.movie(FollowLevel.UPDATES, home=on(3, 1))
    await world.read()
    world.dates(home=on(3, 4))
    moved = ["Dune moved from 1 March to 4 March (at home)."]
    assert await world.next_day() == moved
    assert await world.next_day(2) == [*moved, "Dune is out at home."]


async def test_an_old_date_added_late_is_no_news(world):
    world.movie(FollowLevel.UPDATES)
    await world.read()
    world.dates(home=on(1, 1, 2001))
    assert await world.next_day() == []


async def test_several_changes_are_one_message(world):
    world.movie()
    world.show((3, 1, on(1, 1)))
    await world.read()
    world.dates(cinema=on(5, 1))
    world.episodes((3, 1, on(1, 1)), (4, 1, on(5, 14)))
    [message] = await world.next_day()
    assert set(message.split("\n")) == {
        "Dune is in cinemas from 1 May.",
        "Silo: season 4 starts 14 May.",
    }


async def test_a_message_without_titles(world, mocker):
    world.movie()
    await world.read()
    world.dates(cinema=on(5, 1))
    await world.next_day()
    [notice] = world.notices.hand_out(NoticeDetail.DISCREET)
    assert notice.content == "There is news about something you follow."


async def test_a_movie_that_reaches_the_cinemas_is_told_once(world):
    world.movie(cinema=on(3, 3), home=on(6, 1))
    await world.read()
    assert await world.next_day() == []
    told = ["Dune is in cinemas now."]
    assert await world.next_day() == told
    assert await world.next_day() == told


async def test_cinemas_are_told_after_the_service_was_off_for_days(world):
    world.movie(cinema=on(3, 3))
    await world.read()
    assert await world.next_day(6) == ["Dune is in cinemas now."]


async def test_a_movie_that_is_out_at_home_too_is_not_told_for_the_cinema(world):
    world.movie(FollowLevel.UPDATES, cinema=on(3, 3), home=on(3, 3))
    await world.read()
    assert await world.next_day(2) == ["Dune is out at home."]


def _with_season(world, *seasons: Season) -> None:
    show = world.torrent.series_episodes.return_value
    world.torrent.series_episodes.return_value = show.model_copy(
        update={"seasons": [*show.seasons, *seasons]}
    )


async def test_a_season_without_a_date_is_announced_once(world):
    world.show((3, 1, on(1, 1)))
    await world.read()
    before = world.torrent.series_episodes.return_value
    told = ["Silo: season 4 was announced, no date yet."]
    _with_season(world, Season(season=4))
    assert await world.next_day() == told
    world.torrent.series_episodes.return_value = before
    assert await world.next_day() == told
    _with_season(world, Season(season=4))
    assert await world.next_day() == told
    world.episodes((3, 1, on(1, 1)), (4, 1, on(5, 14)))
    assert await world.next_day() == [*told, "Silo: season 4 starts 14 May."]


async def test_only_the_seasons_that_are_listed_are_announced(world):
    world.show((3, 1, on(1, 1)))
    await world.read()
    before = world.torrent.series_episodes.return_value
    # A mistake on TMDB, corrected the day after.
    _with_season(world, Season(season=2027))
    told = ["Silo: season 2027 was announced, no date yet."]
    assert await world.next_day() == told
    world.torrent.series_episodes.return_value = before
    assert await world.next_day() == told
    _with_season(world, Season(season=4))
    assert await world.next_day() == [*told, "Silo: season 4 was announced, no date yet."]


async def test_a_season_announced_with_its_date_is_one_update(world):
    world.show((3, 1, on(1, 1)))
    await world.read()
    _with_season(world, Season(season=4, air_date=on(5, 14)))
    assert await world.next_day() == ["Silo: season 4 starts 14 May."]


async def test_a_season_known_only_since_an_update_is_no_news(world, store):
    world.show((3, 1, on(1, 1)))
    _with_season(world, Season(season=4))
    await world.read()
    with store.transaction() as cur:
        cur.execute("UPDATE release_reading SET seasons = NULL")
    assert await world.next_day() == []


async def test_messages_off_adds_nothing(world, mocker):
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.OFF)
    world.movie()
    await world.read()
    world.dates(cinema=on(5, 1))
    assert await world.next_day() == []


# --- when it reads ---


async def test_a_new_title_is_read_at_once_and_the_others_in_the_morning(world):
    world.movie()
    await world.read()
    world.clock(DAY + timedelta(days=1), hour=1)
    world.show()
    await world.reader.tick()
    assert world.torrent.movie_availability.await_count == 1
    assert world.torrent.series_episodes.await_count == 1
    world.clock(DAY + timedelta(days=1))
    await world.reader.tick()
    await world.reader.tick()
    assert world.torrent.movie_availability.await_count == 2


async def test_one_title_that_fails_does_not_stop_the_others(world):
    world.movie(cinema=on(5, 1))
    world.show()
    world.torrent.series_episodes.side_effect = AppException(
        status_code=503, code=ErrorCode.TMDB_UNAVAILABLE, detail="down"
    )
    await world.read()
    assert [r.title for r in world.reader.upcoming().releases] == ["Dune"]
    await world.reader.tick()
    assert world.torrent.series_episodes.await_count == 2
    assert world.torrent.movie_availability.await_count == 1


async def test_an_answer_that_makes_no_sense_does_not_stop_the_others(world):
    world.movie(cinema=on(5, 1))
    world.show()
    world.torrent.series_episodes.side_effect = ValueError("not json")
    await world.read()
    assert [r.title for r in world.reader.upcoming().releases] == ["Dune"]


async def test_what_is_playing_is_listed_beside_its_home_date(world):
    world.movie(cinema=on(2, 1), home=on(3, 4))
    await world.read()
    ahead = world.reader.upcoming()
    assert [(m.title, m.home_date) for m in ahead.in_cinemas] == [("Dune", on(3, 4))]
    assert [r.day for r in ahead.releases] == [on(3, 4)]
    world.clock(on(3, 4))
    assert world.reader.upcoming().in_cinemas == []


@pytest.mark.parametrize(
    ("seasons", "episodes", "awaited"),
    [
        ([1, 2, 3], [(1, 1, on(1, 1)), (2, 1, on(2, 1))], (3, False, on(2, 1))),
        ([1], [(1, 1, on(1, 1)), (1, 2, None)], (1, True, on(1, 1))),
        ([1], [(1, 1, on(1, 1)), (1, 2, None), (1, 3, on(1, 9))], (None, False, on(1, 9))),
        ([1], [(1, 1, on(1, 1))], (None, False, on(1, 1))),
        ([1], [], (1, False, None)),
        ([], [], (None, False, None)),
    ],
)
async def test_a_show_says_what_it_waits_for(world, seasons, episodes, awaited):
    world.show()
    world.torrent.series_episodes.return_value = SeriesEpisodesResponse(
        tmdb_id=SILO,
        seasons=[Season(season=season) for season in seasons],
        episodes=[Episode(season=s, episode=e, air_date=day) for s, e, day in episodes],
        status="Returning Series",
    )
    await world.read()
    [show] = world.reader.upcoming().undated
    assert show.is_read
    assert (show.awaited_season, show.is_rest_of_season, show.last_episode_on) == awaited


async def test_a_season_that_started_without_episode_dates_is_under_way(world):
    world.show()
    world.torrent.series_episodes.return_value = SeriesEpisodesResponse(
        tmdb_id=SILO,
        seasons=[Season(season=1), Season(season=2, air_date=on(2, 20))],
        episodes=[Episode(season=1, episode=1, air_date=on(1, 1))],
        status="Returning Series",
    )
    await world.read()
    [show] = world.reader.upcoming().undated
    assert (show.awaited_season, show.is_rest_of_season) == (2, True)


async def test_what_is_awaited_holds_when_the_last_date_passes(world):
    world.show((1, 1, on(1, 1)), (2, 1, on(3, 2)), (2, 2, None))
    await world.read()
    assert world.reader.upcoming().undated == []
    world.clock(on(3, 3), hour=1)
    [show] = world.reader.upcoming().undated
    assert (show.awaited_season, show.is_rest_of_season) == (2, True)
    assert show.last_episode_on == on(3, 2)


async def test_a_title_whose_dates_were_not_read_says_so(world):
    world.show()
    assert [t.is_read for t in world.reader.upcoming().undated] == [False]


async def test_a_movie_is_listed_once_on_its_first_day_in_cinemas(world):
    world.movie(cinema=DAY)
    await world.read()
    ahead = world.reader.upcoming()
    assert (len(ahead.in_cinemas), ahead.releases) == (1, [])


async def test_a_reading_of_an_older_version_is_completed_without_news(world, store):
    world.show((1, 1, on(1, 1)))
    await world.read()
    with store.transaction() as cur:
        for column in ("awaited_season", "is_rest", "last_episode_on", "is_complete"):
            cur.execute(f"ALTER TABLE release_reading DROP COLUMN {column}")
    world.reader._store = ReleaseStore(store, world.notices)
    assert not world.reader.upcoming().undated[0].is_read
    world.clock(DAY + timedelta(days=1), hour=2)
    assert await world.read() == []
    [show] = world.reader.upcoming().undated
    assert (show.is_read, show.last_episode_on) == (True, on(1, 1))
    calls = world.torrent.series_episodes.await_count
    await world.read()
    assert world.torrent.series_episodes.await_count == calls


async def test_news_found_while_completing_waits_for_the_daily_reading(world, store):
    world.show((4, 1, on(5, 14)))
    await world.read()
    with store.transaction() as cur:
        cur.execute("UPDATE release_reading SET is_complete = 0")
    world.episodes((4, 1, on(5, 20)))
    world.clock(DAY + timedelta(days=1), hour=2)
    assert await world.read() == []
    assert await world.next_day() == ["Silo: season 4 moved from 14 May to 20 May."]


async def test_an_episode_numbered_zero(world):
    world.show((5, 0, on(4, 1)), (5, 1, on(5, 1)))
    await world.read()
    first = world.reader.upcoming().releases[0]
    assert (first.season, first.episode) == (5, 0)


async def test_news_held_back_is_not_overdue(world):
    world.movie()
    await world.read()
    world.dates(cinema=on(5, 1))
    await world.next_day()
    assert world.notices.oldest_waiting(NoticeDetail.OFF) is None
    assert world.notices.oldest_waiting(NoticeDetail.FULL) is not None


async def test_a_title_nobody_follows_is_forgotten(world):
    world.movie(cinema=on(5, 1))
    await world.read()
    world.watchlist.remove(MediaType.MOVIE, DUNE)
    await world.reader.tick()
    world.movie(cinema=on(6, 1))
    assert await world.next_day() == []


# --- the list ahead ---


async def test_upcoming_lists_what_is_ahead_soonest_first(world):
    world.movie(FollowLevel.UPDATES, cinema=on(4, 1), home=on(7, 1))
    world.show((3, 1, on(1, 1)), (3, 8, on(2, 28)), (3, 9, on(3, 7)), (3, 10, on(3, 14)))
    world.episodes(
        (3, 1, on(1, 1)), (3, 9, on(3, 7)), (3, 10, on(3, 14)), (4, 1, on(6, 1)), (4, 2, on(6, 8))
    )
    await world.read()
    ahead = world.reader.upcoming()
    assert [(r.kind, r.day, r.season, r.episode) for r in ahead.releases] == [
        (ReleaseKind.EPISODE, on(3, 7), 3, 9),
        (ReleaseKind.CINEMA, on(4, 1), None, None),
        (ReleaseKind.SEASON_START, on(6, 1), 4, None),
        (ReleaseKind.HOME, on(7, 1), None, None),
    ]
    assert ahead.releases[1].level is FollowLevel.UPDATES
    assert ahead.undated == [] and ahead.read_at is not None
    # After the day of an episode the next one shows, before any new reading.
    world.clock(on(3, 8), hour=0)
    assert world.reader.upcoming().releases[0].episode == 10


async def test_undated_leaves_out_what_is_out_or_over(world):
    world.show((1, 1, on(1, 1)))
    assert [t.title for t in world.reader.upcoming().undated] == ["Silo"]
    world.episodes((1, 1, on(1, 1)), status="Ended")
    world.movie(home=on(1, 1))
    await world.read()
    ahead = world.reader.upcoming()
    assert ahead.undated == [] and [t.ending for t in ahead.ended] == [TitleEnding.ENDED]


async def test_a_cancelled_show_with_a_date_ahead_is_listed_by_its_date(world):
    world.show()
    world.episodes((1, 1, on(3, 9)), status="Canceled")
    await world.read()
    ahead = world.reader.upcoming()
    assert len(ahead.releases) == 1 and ahead.ended == []


@pytest.mark.parametrize("level", list(FollowLevel))
@pytest.mark.parametrize(
    ("status", "text"), [("Canceled", "Silo was cancelled."), ("Ended", "Silo has ended.")]
)
async def test_the_end_of_a_show_is_told_once(world, level, status, text):
    world.show((1, 1, on(1, 1)), level=level)
    assert await world.read() == []
    world.episodes((1, 1, on(1, 1)), status=status)
    assert await world.next_day() == [text]
    assert await world.next_day() == [text], "still the one message"


async def test_a_cancelled_movie_is_told_and_loses_its_dates(world):
    world.movie(home=on(5, 1))
    await world.read()
    world.torrent.movie_availability.return_value = MovieAvailability(
        home_date=on(5, 1), is_cancelled=True
    )
    assert await world.next_day() == ["Dune was cancelled."]
    ahead = world.reader.upcoming()
    assert ahead.releases == [] and ahead.undated == []
    assert [t.title for t in ahead.ended] == ["Dune"]


async def test_a_show_that_was_over_when_followed_is_no_news(world):
    world.show()
    world.episodes((1, 1, on(1, 1)), status="Canceled")
    assert await world.read() == [] and await world.next_day() == []


async def test_a_cancelled_show_that_is_called_ended_later_is_no_news(world):
    world.show()
    await world.read()
    world.episodes((1, 1, on(1, 1)), status="Canceled")
    told = await world.next_day()
    world.episodes((1, 1, on(1, 1)), status="Ended")
    assert await world.next_day() == told == ["Silo was cancelled."]


async def test_a_show_that_comes_back_can_end_again(world):
    world.show()
    world.episodes((1, 1, on(1, 1)), status="Canceled")
    await world.read()
    world.episodes((1, 1, on(1, 1)))
    assert await world.next_day() == []
    assert [t.title for t in world.reader.upcoming().undated] == ["Silo"]
    world.episodes((1, 1, on(1, 1)), status="Canceled")
    assert len(await world.next_day()) == 1


async def test_the_first_episode_is_the_start_of_its_season(world):
    world.show((4, 1, on(5, 14)), (4, 2, on(5, 14)))
    await world.read()
    assert [r.kind for r in world.reader.upcoming().releases] == [ReleaseKind.SEASON_START]


# --- levels and routes ---


def test_updates_only_never_downloads(world, app_client, context, store):
    world.movie(FollowLevel.UPDATES, home=on(1, 1))
    url = f"/api/v1/watchlist/movie/{DUNE}/follow/check"
    assert app_client.post(url).json() == {"submitted": []}
    world.torrent.pick_torrent.assert_not_called()
    assert store.list_jobs() == []
    world.show((1, 1, on(1, 1)), level=FollowLevel.UPDATES)
    url = f"/api/v1/watchlist/show/{SILO}/follow/check"
    assert app_client.post(url).json() == {"submitted": []}
    assert store.list_jobs() == []


def test_a_level_can_be_set_and_is_kept_when_left_out(world, app_client):
    world.movie()
    url = f"/api/v1/watchlist/movie/{DUNE}/follow"
    for body, paused in (({"level": "updates"}, True), ({}, True), ({"level": "download"}, False)):
        assert app_client.put(url, json=body).json()["movie"]["paused"] is paused
    world.show()
    url = f"/api/v1/watchlist/show/{SILO}/follow"
    start = {"start": {"mode": "new_only"}}
    for level, paused in (("updates", True), (None, True), ("download", False)):
        body = {**start, "level": level}
        assert app_client.put(url, json=body).json()["follow"]["paused"] is paused


def test_routes(world, app_client, unauthed_client, mocker):
    assert app_client.get(UPCOMING).json()["releases"] == []
    today = datetime.now().astimezone().date()
    week = timedelta(days=7)
    world.dates(cinema=today - week, home=today + week)
    body = app_client.get(f"/api/v1/watchlist/movie/{DUNE}/release").json()
    assert (body["in_cinemas"], body["out_at_home"]) == (True, False)
    world.dates(home=today - week)
    body = app_client.get(f"/api/v1/watchlist/movie/{DUNE}/release").json()
    assert (body["in_cinemas"], body["out_at_home"]) == (False, True)


def test_routes_need_a_key(unauthed_client):
    assert unauthed_client.get(UPCOMING).status_code == 403


def test_a_followed_title_carries_its_level(world, app_client, jellyfin_client):
    world.movie(FollowLevel.UPDATES)
    jellyfin_client.library_tmdb_ids.return_value = LibraryTmdbIdsResponse(
        media_type=MediaType.MOVIE, tmdb_ids=[]
    )
    found = {"tmdb_id": DUNE, "media_type": "movie", "title": "Dune"}
    world.torrent.search_tmdb.return_value = {"status": "success", "data": [found]}
    [result] = app_client.get("/api/v1/search/tmdb?query=dune").json()["data"]
    assert (result["watchlist_kind"], result["follow_level"]) == ("following", "updates")


async def test_the_list_says_whether_a_movie_is_out(world, app_client, jellyfin_client):
    jellyfin_client.library_tmdb_ids.return_value = LibraryTmdbIdsResponse(
        media_type=MediaType.MOVIE, tmdb_ids=[]
    )
    world.movie(FollowLevel.UPDATES, cinema=on(2, 1), home=on(4, 1))

    def release():
        return app_client.get("/api/v1/watchlist").json()["items"][0]["movie"]["release"]

    assert release() is None
    await world.read()
    assert (release()["in_cinemas"], release()["out_at_home"]) == (True, False)
    world.clock(on(4, 1))
    assert (release()["in_cinemas"], release()["out_at_home"]) == (False, True)


async def test_upcoming_says_which_movies_are_in_cinemas(world):
    world.movie(cinema=on(2, 1), home=on(7, 1))
    await world.read()
    assert [(r.kind, r.in_cinemas) for r in world.reader.upcoming().releases] == [
        (ReleaseKind.HOME, True)
    ]
    world.dates(cinema=on(2, 1))
    await world.next_day()
    ahead = world.reader.upcoming()
    assert ahead.releases == [] and ahead.undated == []
    assert [m.home_date for m in ahead.in_cinemas] == [None]

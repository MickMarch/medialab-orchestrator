"""One card per title, in the first group that applies."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from medialab_contracts import (
    AttentionCause,
    AttentionKind,
    Episode,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    MediaType,
    MovieAvailability,
    MovieFollowRequest,
    NoticeDetail,
    PartState,
    Role,
    Season,
    SeriesEpisodesResponse,
    ShowOrigin,
    TitleDetail,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import coming_up
from medialab_orchestrator.services import releases as release_service
from medialab_orchestrator.services.coming_up import READY_FOR
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.store import JobStatus
from medialab_orchestrator.store.watchlist import LookingFor, MovieJobs, WantedEpisode

SEVERANCE, DUNE = 95396, 438631
SOON = date.today() + timedelta(days=30)
LATER = SOON + timedelta(days=30)
LONG_AGO = date(2020, 1, 1)


@pytest.fixture
def world(context):
    return World(context)


class World:
    def __init__(self, context) -> None:
        self.context, self.store = context, context.store
        self.watchlist, self.torrent = context.watchlist, context.torrent
        self.count = 0
        self.torrent.transfers.return_value = {"data": []}
        self.torrent.title_detail.side_effect = lambda media_type, tmdb_id: TitleDetail(
            media_type=media_type, tmdb_id=tmdb_id, title="Arrival", year="2016", poster_path="/a"
        )

    def job(
        self, status, season=None, episode=None, *, tmdb_id=SEVERANCE, kind=MediaType.SHOW, **more
    ):
        self.count += 1
        torrent_hash = more.pop("torrent_hash", f"{self.count:040x}")
        job = self.store.create_job(
            torrent_hash=torrent_hash,
            release_name=f"release.{self.count}",
            media_type=kind,
            tmdb_id=tmdb_id,
            season=season,
            episode=episode,
        )
        if status is JobStatus.DONE:
            return self.context.notices.finish_job(job.id, NoticeDetail.OFF)
        return self.store.update_job(job.id, status=status, **more)

    def show(self, level=FollowLevel.DOWNLOAD) -> None:
        self.watchlist.add(MediaType.SHOW, SEVERANCE, WatchlistAddRequest(title="Severance"))
        start = FollowStart(mode=FollowStartMode.NEW_ONLY)
        self.watchlist.follow(SEVERANCE, FollowRequest(start=start, level=level))

    def movie(self, level=FollowLevel.DOWNLOAD, **days) -> None:
        self.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"))
        self.watchlist.follow_movie(DUNE, MovieFollowRequest(level=level))
        availability = MovieAvailability(**days)
        self.watchlist.mark_movie_checked(DUNE, datetime.now(UTC), availability)
        self.torrent.movie_availability.return_value = availability

    async def dates(self, *episodes: tuple[int, int, date], status="Returning Series") -> None:
        self.torrent.series_episodes.return_value = SeriesEpisodesResponse(
            tmdb_id=SEVERANCE,
            seasons=[Season(season=s) for s in sorted({e[0] for e in episodes})],
            episodes=[Episode(season=s, episode=e, air_date=day) for s, e, day in episodes],
            status=status,
        )
        await self.context.releases.tick()

    def wants(self, *episodes: WantedEpisode, since: datetime | None = None) -> None:
        since = since or datetime.now(UTC)
        self.watchlist.set_looking_for(SEVERANCE, LookingFor(since, list(episodes)))

    async def page(self):
        return await self.context.coming_up.read()


def codes(card) -> list:
    return [(part.season, part.episode, part.state) for part in card.parts]


async def test_nothing_was_added(world):
    page = await world.page()
    assert not (page.attention or page.downloading or page.waiting or page.ready or page.out_now)
    world.torrent.transfers.assert_not_awaited()


async def test_a_show_in_several_states_is_one_card_with_its_episodes_in_order(world):
    world.show()
    world.job(JobStatus.DOWNLOADING, 2, 7)
    world.job(JobStatus.DOWNLOAD_SUBMITTED, 2, 8)
    world.job(JobStatus.RENAME, 2, 6)
    world.job(JobStatus.DONE, 2, 5)
    world.job(JobStatus.DONE, 1)
    stuck = world.job(JobStatus.NEEDS_ATTENTION, 2, 4)
    await world.dates((2, 9, SOON), (3, 1, LATER))
    page = await world.page()

    [card] = page.downloading
    assert codes(card) == [
        (1, None, PartState.READY),
        (2, 5, PartState.READY),
        (2, 6, PartState.FINISHING),
        (2, 7, PartState.DOWNLOADING),
        (2, 8, PartState.WAITING),
    ]
    assert card.title == "Severance"
    assert card.next_release.day == SOON
    assert not (page.waiting or page.ready or page.not_out.releases)

    [problem] = page.attention
    assert (problem.job_id, problem.season, problem.episode) == (stuck.id, 2, 4)
    assert problem.kind is AttentionKind.STUCK_DOWNLOAD
    assert problem.cause is AttentionCause.OTHER


@pytest.mark.parametrize(
    ("status", "group"),
    [
        (JobStatus.DOWNLOADING, "downloading"),
        (JobStatus.STOP_SEEDING, "downloading"),
        (JobStatus.SCAN, "downloading"),
        (JobStatus.DOWNLOAD_SUBMITTED, "waiting"),
        (JobStatus.FAILED, "waiting"),
        (JobStatus.DONE, "ready"),
    ],
)
async def test_the_group_of_a_download(world, status, group):
    world.job(status, 1, 1)
    page = await world.page()
    groups = {name: len(getattr(page, name)) for name in ("downloading", "waiting", "ready")}
    assert groups == {**dict.fromkeys(groups, 0), group: 1}
    assert page.attention == []


async def test_a_failed_download_without_a_torrent_is_not_tried_again(world):
    world.job(JobStatus.FAILED, 1, 1, torrent_hash=None)
    page = await world.page()
    assert len(page.attention) == 1
    assert page.waiting == []


@pytest.mark.parametrize("status", [JobStatus.DELETED, JobStatus.DISMISSED])
async def test_what_is_settled_is_gone(world, status):
    world.job(status, 1, 1)
    page = await world.page()
    assert not (page.attention or page.downloading or page.waiting or page.ready)


async def test_ready_is_a_week_newest_first(world):
    world.job(JobStatus.DONE, tmdb_id=1, kind=MediaType.MOVIE)
    world.job(JobStatus.DONE, tmdb_id=2, kind=MediaType.MOVIE)
    old = world.job(JobStatus.DONE, tmdb_id=3, kind=MediaType.MOVIE)
    before = datetime.now(UTC) - READY_FOR - timedelta(hours=1)
    with world.store.transaction() as cur:
        cur.execute(
            "UPDATE notification SET created_at = ? WHERE source = ?", (before.isoformat(), old.id)
        )
    assert [card.tmdb_id for card in (await world.page()).ready] == [2, 1]


async def test_a_title_off_the_list_is_looked_up_once(world):
    world.job(JobStatus.DONE, tmdb_id=1, kind=MediaType.MOVIE)
    await world.page()
    [card] = (await world.page()).ready
    assert (card.title, card.year, card.poster_path, card.level) == ("Arrival", "2016", "/a", None)
    world.torrent.title_detail.assert_awaited_once()


async def test_a_title_that_cannot_be_looked_up_keeps_its_release_name(world):
    world.torrent.title_detail.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    world.job(JobStatus.DOWNLOADING, tmdb_id=1, kind=MediaType.MOVIE)
    [card] = (await world.page()).downloading
    assert card.title == "release.1"


async def test_a_failed_lookup_waits_and_leaves_room_for_the_others(world):
    world.torrent.title_detail.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    for tmdb_id in range(1, 13):
        world.job(JobStatus.DOWNLOADING, tmdb_id=tmdb_id, kind=MediaType.MOVIE)
    for _ in range(4):
        await world.page()
    asked = [call.args[1] for call in world.torrent.title_detail.await_args_list]
    assert sorted(asked) == list(range(1, 13))


async def test_open_pages_share_a_reading(world):
    world.job(JobStatus.DOWNLOADING, tmdb_id=1, kind=MediaType.MOVIE)
    pages = await asyncio.gather(*(world.context.coming_up.current() for _ in range(5)))
    assert all(page is pages[0] for page in pages)
    world.torrent.transfers.assert_awaited_once()


async def test_what_is_downloaded_but_not_placed_is_almost_ready(world):
    world.job(JobStatus.FAILED, 1, 1, last_error="RENAME: no space")
    [card] = (await world.page()).downloading
    assert codes(card) == [(1, 1, PartState.FINISHING)]


async def test_downloads_without_a_title_are_not_one_card(world):
    world.job(JobStatus.DOWNLOADING, tmdb_id=0, kind=MediaType.MOVIE)
    world.job(JobStatus.DOWNLOADING, tmdb_id=0, kind=MediaType.MOVIE)
    assert len((await world.page()).downloading) == 2
    world.torrent.title_detail.assert_not_awaited()


async def test_a_better_copy_on_its_way_hides_the_one_it_replaces(world):
    world.job(JobStatus.DONE, tmdb_id=1, kind=MediaType.MOVIE)
    world.job(JobStatus.DOWNLOADING, tmdb_id=1, kind=MediaType.MOVIE)
    [card] = (await world.page()).downloading
    assert codes(card) == [(None, None, PartState.DOWNLOADING)]


async def test_two_copies_in_the_library_are_one_row(world):
    world.job(JobStatus.DONE, 1, 1)
    world.job(JobStatus.DONE, 1, 1)
    [card] = (await world.page()).ready
    assert codes(card) == [(1, 1, PartState.READY)]


# --- the list ---


async def test_a_movie_that_is_looked_for_waits(world):
    world.movie(home_date=LONG_AGO)
    await world.context.releases.tick()
    page = await world.page()
    [card] = page.waiting
    assert (card.title, card.looking_for, card.parts) == ("Dune", 1, [])
    assert page.out_now == []


async def test_a_movie_that_is_out_and_only_followed_for_news_stays_findable(world):
    world.movie(FollowLevel.UPDATES, home_date=LONG_AGO)
    await world.context.releases.tick()
    page = await world.page()
    assert [title.title for title in page.out_now] == ["Dune"]
    assert page.waiting == []


async def test_a_movie_that_stopped_needs_attention_once(world):
    world.movie(home_date=LONG_AGO)
    job = world.job(JobStatus.DISMISSED, tmdb_id=DUNE, kind=MediaType.MOVIE)
    world.watchlist.set_movie_jobs(DUNE, MovieJobs(job.id))
    await world.context.releases.tick()
    page = await world.page()
    [problem] = page.attention
    assert problem.kind is AttentionKind.MOVIE_STOPPED
    assert page.out_now == []
    world.store.update_job(job.id, status=JobStatus.NEEDS_ATTENTION)
    [problem] = (await world.page()).attention
    assert problem.kind is AttentionKind.STUCK_DOWNLOAD


async def test_a_movie_with_two_dates_is_listed_once(world):
    world.movie(cinema_date=SOON, home_date=LATER)
    await world.context.releases.tick()
    not_out = (await world.page()).not_out
    assert [release.day for release in not_out.releases] == [SOON]


async def test_a_movie_in_cinemas_is_listed_once(world, mocker):
    world.movie(cinema_date=date.today() - timedelta(days=5), home_date=LATER)
    await world.context.releases.tick()
    not_out = (await world.page()).not_out
    assert [movie.home_date for movie in not_out.in_cinemas] == [LATER]
    assert not_out.releases == []


async def test_a_show_whose_episodes_are_looked_for_waits(world):
    world.show()
    await world.dates((2, 9, SOON))
    world.wants(*[WantedEpisode(1, n, 1) for n in (1, 2, 3)])
    page = await world.page()
    [card] = page.waiting
    assert (card.looking_for, card.next_release.episode) == (3, 9)
    assert page.not_out.releases == []
    world.watchlist.set_paused(MediaType.SHOW, SEVERANCE, True)
    page = await world.page()
    assert page.waiting == []
    assert len(page.not_out.releases) == 1


@pytest.mark.parametrize(
    ("scope", "left"), [((1, 2), 2), ((1, None), 1), ((None, None), 0), ((3, None), 3)]
)
@pytest.mark.parametrize("status", [JobStatus.DOWNLOADING, JobStatus.DONE])
async def test_what_was_fetched_by_hand_is_not_looked_for(world, scope, left, status):
    world.show()
    wanted = [WantedEpisode(1, 1, 1), WantedEpisode(1, 2, 1), WantedEpisode(2, 1, 2)]
    world.wants(*wanted, since=datetime.now(UTC) - timedelta(hours=1))
    # A check that failed read nothing.
    world.watchlist.mark_checked(SEVERANCE, datetime.now(UTC) + timedelta(hours=1))
    world.job(status, *scope)
    page = await world.page()
    [card] = page.downloading + page.waiting + page.ready
    assert card.looking_for == left


async def test_a_download_from_before_the_last_check_brings_nothing_new(world):
    world.show()
    job = world.job(JobStatus.DONE)
    world.wants(WantedEpisode(2, 1, 2))
    # Renamed since: that is no new download.
    world.store.update_job(job.id, placed_paths=["x"])
    [card] = (await world.page()).waiting
    assert card.looking_for == 1


def test_a_retry_looks_at_the_show_at_once(app_client, world, mocker):
    wake = mocker.patch.object(world.context.follow_poller, "wake")
    world.show()
    show = f"/api/v1/watchlist/show/{SEVERANCE}"
    assert app_client.delete(f"{show}/episodes/1/1/submission").status_code == 204
    assert wake.call_count == 1


async def test_every_followed_title_is_somewhere(world, mocker):
    """Also before its dates were read, and after the show has ended."""
    world.show()
    world.movie()
    assert {title.title for title in (await world.page()).not_out.undated} == {"Severance", "Dune"}
    mocker.patch.object(release_service, "DAILY_READING_HOUR", 0)
    await world.dates((1, 1, LONG_AGO), status="Ended")
    assert [title.title for title in (await world.page()).not_out.ended] == ["Severance"]


def test_the_endpoint_needs_the_key_and_answers(app_client, world):
    world.job(JobStatus.DOWNLOADING, 1, 1)
    body = app_client.get("/api/v1/coming-up").json()
    assert body["downloading"][0]["parts"][0]["state"] == "downloading"
    assert app_client.get("/api/v1/coming-up", headers={"X-API-Key": "no"}).status_code == 403


def _from(country: str | None):
    return lambda tmdb_id: ShowOrigin(tmdb_id=tmdb_id, country=country)


async def test_a_show_that_shares_its_name_has_its_country_everywhere(world):
    world.torrent.show_origin.side_effect = _from("UK")
    world.show()
    world.job(JobStatus.DOWNLOADING, 1, 1)
    world.job(JobStatus.NEEDS_ATTENTION, 1, 2)
    page = await world.page()
    assert [entry.country for entry in (*page.downloading, *page.attention)] == ["UK", "UK"]


async def test_a_show_with_only_a_problem_has_its_country(world):
    world.torrent.show_origin.side_effect = _from("UK")
    world.job(JobStatus.NEEDS_ATTENTION, 1, 2)
    assert [card.country for card in (await world.page()).delayed] == ["UK"]


async def test_a_show_that_is_not_out_yet_has_its_country(world):
    world.torrent.show_origin.side_effect = _from("UK")
    world.show()
    await world.dates((3, 1, SOON))
    assert {title.country for title in (await world.page()).not_out.releases} == {"UK"}


@pytest.mark.parametrize("status", ["Ended", "Returning Series"])
async def test_a_show_without_a_date_has_its_country(world, status):
    world.torrent.show_origin.side_effect = _from("UK")
    world.show()
    await world.dates((1, 1, LONG_AGO), status=status)
    not_out = (await world.page()).not_out
    assert [title.country for title in (*not_out.undated, *not_out.ended)] == ["UK"]


async def test_a_movie_is_never_asked_for_its_country_and_a_show_once(world):
    world.show()
    world.movie()
    world.job(JobStatus.DOWNLOADING, 1, 1)
    world.job(JobStatus.DOWNLOADING, tmdb_id=DUNE, kind=MediaType.MOVIE)
    await world.page()
    await world.page()
    world.torrent.show_origin.assert_awaited_once_with(SEVERANCE)


async def test_the_page_is_there_when_no_country_can_be_read(world):
    world.torrent.show_origin.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    world.show()
    world.job(JobStatus.DOWNLOADING, 1, 1)
    [card] = (await world.page()).downloading
    assert (card.title, card.country) == ("Severance", None)


async def test_a_country_is_asked_again_after_a_day_and_kept_until_then(world, mocker):
    world.torrent.show_origin.side_effect = _from("UK")
    world.show()
    world.job(JobStatus.DOWNLOADING, 1, 1)
    await world.page()
    mocker.patch.object(coming_up, "datetime", wraps=datetime).now.return_value = datetime.now(
        UTC
    ) + timedelta(days=2)
    world.torrent.show_origin.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    [card] = (await world.page()).downloading
    assert (card.country, world.torrent.show_origin.await_count) == ("UK", 2)


async def test_more_shows_than_one_visit_asks_for_all_get_their_country(world):
    world.torrent.show_origin.side_effect = _from("UK")
    for tmdb_id in range(1, 13):
        world.job(JobStatus.DOWNLOADING, 1, 1, tmdb_id=tmdb_id)
    await world.page()
    assert {card.country for card in (await world.page()).downloading} == {"UK"}


async def test_a_title_that_waits_for_an_admin_is_listed_once(world):
    world.show()
    world.job(JobStatus.NEEDS_ATTENTION, 1, 2)
    await world.dates((3, 1, SOON))
    page = await world.page()
    theirs, all_of_it = (
        coming_up.page_for(Asker(role=role), page, world.context.household, [])
        for role in (Role.GENERAL, Role.ADMIN)
    )
    assert ([c.tmdb_id for c in theirs.waiting], theirs.not_out.releases) == ([SEVERANCE], [])
    assert (all_of_it.waiting, len(all_of_it.not_out.releases)) == ([], 1)

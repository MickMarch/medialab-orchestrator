"""One card per title, in the first group that applies."""

import asyncio
import json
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
    LimitReason,
    MediaType,
    MissReason,
    MovieAvailability,
    MovieFollowRequest,
    NoticeDetail,
    PartState,
    Role,
    Season,
    SeriesEpisodesResponse,
    ShowOrigin,
    StuckReason,
    TitleDetail,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import coming_up
from medialab_orchestrator.services import releases as release_service
from medialab_orchestrator.services.attention import NOBODY_SHARES_MESSAGE
from medialab_orchestrator.services.attention_items import items_for
from medialab_orchestrator.services.coming_up import READY_FOR
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.store import JobStatus
from medialab_orchestrator.store.limit_requests import LimitRequest
from medialab_orchestrator.store.watchlist import LookingFor, MovieJobs, WantedEpisode

SEVERANCE, DUNE = 95396, 438631
SOON = date.today() + timedelta(days=30)
LATER = SOON + timedelta(days=30)
LONG_AGO = date(2020, 1, 1)
SECTIONS = ("needs_you", "downloading", "waiting", "ready")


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
        added_by = more.pop("added_by", None)
        job = self.store.create_job(
            torrent_hash=torrent_hash,
            release_name=f"release.{self.count}",
            media_type=kind,
            tmdb_id=tmdb_id,
            season=season,
            episode=episode,
            added_by=added_by,
        )
        if status is JobStatus.DONE:
            return self.context.notices.finish_job(job.id, NoticeDetail.OFF)
        return self.store.update_job(job.id, status=status, **more)

    def ask_over_limit(self, season=None, episode=None) -> None:
        self.context.limits.requests.ask(
            LimitRequest(
                media_type=MediaType.SHOW,
                tmdb_id=SEVERANCE,
                season=season,
                episode=episode,
                is_listed=season is None,
                title="Severance",
                year=2022,
                owner_id="a",
                reason=LimitReason.SIZE,
                size_bytes=1,
            )
        )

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

    def seen_by(self, page, role=Role.ADMIN, **who):
        asker = Asker(role=role, **who)
        items = items_for(self.context, asker, page.attention)
        return coming_up.page_for(page, self.context.household, items, coming_up.GoingOn())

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
    [card] = page.waiting
    assert (card.parts, card.is_delayed) == ([], True)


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
    assert [card.country for card in (await world.page()).waiting] == ["UK"]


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
    for role, group in ((Role.GENERAL, "waiting"), (Role.ADMIN, "needs_you")):
        seen = world.seen_by(page, role)
        groups = {name: len(getattr(seen, name)) for name in SECTIONS}
        assert groups == {**dict.fromkeys(SECTIONS, 0), group: 1}
        assert seen.not_out.releases == []


def eps(*numbers: int, season: int = 1) -> list[WantedEpisode]:
    return [WantedEpisode(season, n, season) for n in numbers]


def counts(card) -> dict:
    return card.counts.model_dump(exclude_defaults=True)


def transfer(job, *, progress=0.5, idle=0) -> dict:
    return {
        "hash": job.torrent_hash,
        "state": "stalledDL",
        "progress": progress,
        "download_speed": 0,
        "idle_seconds": idle,
    }


async def test_the_counts_add_up_to_what_was_asked_for(world):
    world.show()
    asked = eps(*range(1, 11))
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), eps(8, 9, 10), asked, [(1, 1), (1, 2)])
    )
    world.watchlist.record_miss(MediaType.SHOW, SEVERANCE, MissReason.FEW_SHARERS, (1, 8))
    world.watchlist.record_miss(MediaType.SHOW, SEVERANCE, MissReason.NOT_LISTED, (1, 9))
    # Found since then: no longer missing.
    world.watchlist.record_miss(MediaType.SHOW, SEVERANCE, MissReason.NOT_LISTED, (1, 3))
    moving, slow = world.job(JobStatus.DOWNLOADING, 1, 3), world.job(JobStatus.DOWNLOADING, 1, 4)
    world.job(JobStatus.DOWNLOAD_SUBMITTED, 1, 5)
    world.job(JobStatus.NEEDS_ATTENTION, 1, 6)
    world.job(JobStatus.DONE, 1, 7)
    world.torrent.transfers.return_value = {"data": [transfer(moving), transfer(slow, idle=3600)]}
    page = await world.page()
    [card] = world.seen_by(page).needs_you
    assert counts(card) == {
        "asked": 10,
        "ready": 3,
        "downloading": 1,
        "slow": 1,
        "starting": 1,
        "needs_you": 1,
        "not_found": 2,
        "looking_for": 1,
    }
    assert [(m.episode, m.reason) for m in card.not_found] == [
        (8, MissReason.FEW_SHARERS),
        (9, MissReason.NOT_LISTED),
    ]
    [theirs] = world.seen_by(page, Role.GENERAL).downloading
    assert (theirs.counts.needs_you, theirs.counts.with_admin, theirs.groups) == (0, 1, [])


async def test_a_season_in_one_piece_counts_its_episodes(world):
    world.show()
    now = datetime.now(UTC)
    world.watchlist.set_looking_for(SEVERANCE, LookingFor(now, [], eps(1, 2, 3), []))
    world.job(JobStatus.DOWNLOADING, 1)
    world.job(JobStatus.DOWNLOADING, 4, 1)  # asked for by hand
    [card] = (await world.page()).downloading
    assert counts(card) == {"asked": 4, "downloading": 4}


async def test_a_better_copy_on_its_way_leaves_the_episode_ready(world):
    world.show()
    world.watchlist.set_looking_for(SEVERANCE, LookingFor(datetime.now(UTC), [], eps(1), [(1, 1)]))
    world.job(JobStatus.NEEDS_ATTENTION, 1, 1)
    [card] = world.seen_by(await world.page()).needs_you
    assert counts(card) == {"asked": 1, "ready": 1}


async def test_what_was_read_before_the_counts_says_no_total(world):
    world.show()
    world.wants(*eps(1, 2))
    [card] = (await world.page()).waiting
    assert counts(card) == {"looking_for": 2}


@pytest.mark.parametrize(
    ("idle", "state", "group"),
    [
        (3599, PartState.DOWNLOADING, "downloading"),
        (3600, PartState.SLOW, "waiting"),
    ],
)
async def test_slow_is_an_hour_without_data(world, idle, state, group):
    job = world.job(JobStatus.DOWNLOADING, 1, 1)
    world.torrent.transfers.return_value = {"data": [transfer(job, idle=idle)]}
    [card] = getattr(await world.page(), group)
    assert [part.state for part in card.parts] == [state]


async def test_what_is_stuck_is_grouped_by_reason(world):
    nobody = {"last_error": NOBODY_SHARES_MESSAGE}
    for episode in (3, 1, 2):
        world.job(JobStatus.NEEDS_ATTENTION, 1, episode, **nobody)
    half = world.job(JobStatus.NEEDS_ATTENTION, 1, 4, **nobody)
    world.job(JobStatus.FAILED, 1, 5, torrent_hash=None)
    world.torrent.transfers.return_value = {"data": [transfer(half, progress=0.4)]}
    [card] = world.seen_by(await world.page()).needs_you
    assert [(g.reason, [i.episode for i in g.items]) for g in card.groups] == [
        (StuckReason.NOBODY_SHARES, [1, 2, 3]),
        (StuckReason.STOPPED_PARTWAY, [4]),
        (StuckReason.NOT_STARTED, [5]),
    ]
    assert card.groups[1].items[0].progress == 0.4
    assert counts(card) == {"needs_you": 5}


async def test_stuck_downloads_without_a_title_are_cards_of_their_own(world):
    jobs = [world.job(JobStatus.NEEDS_ATTENTION, tmdb_id=0) for _ in range(2)]
    cards = world.seen_by(await world.page()).needs_you
    assert {card.job_id for card in cards} == {job.id for job in jobs}
    assert [len(card.groups) for card in cards] == [1, 1]


async def test_a_movie_says_why_it_was_not_found(world):
    world.movie(home_date=LONG_AGO)
    [card] = (await world.page()).waiting
    assert counts(card) == {"looking_for": 1}
    world.watchlist.record_miss(MediaType.MOVIE, DUNE, MissReason.OTHER_QUALITY)
    [card] = (await world.page()).waiting
    assert counts(card) == {"not_found": 1}
    assert [(m.season, m.episode, m.reason) for m in card.not_found] == [
        (None, None, MissReason.OTHER_QUALITY)
    ]


async def test_a_title_off_the_list_forgets_why(world):
    world.movie(home_date=LONG_AGO)
    world.watchlist.record_miss(MediaType.MOVIE, DUNE, MissReason.OTHER_QUALITY)
    world.watchlist.remove(MediaType.MOVIE, DUNE)
    assert world.watchlist.misses() == {}


def test_one_title_has_the_same_card(app_client, world):
    world.show()
    url = f"/api/v1/titles/show/{SEVERANCE}/status"
    assert app_client.get(url).json()["title"] == "Severance"
    world.job(JobStatus.NEEDS_ATTENTION, 1, 1)
    world.context.coming_up.forget()
    [card] = app_client.get("/api/v1/coming-up").json()["needs_you"]
    assert app_client.get(url).json() == card
    assert app_client.get("/api/v1/titles/show/1/status").status_code == 404


async def test_what_came_once_and_is_not_there_is_counted_too(world):
    world.show()
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), [], eps(1, 2), [(1, 1)])
    )
    world.context.coming_up.forget()
    card = coming_up.status_for(
        await world.page(),
        world.context.household,
        [],
        MediaType.SHOW,
        SEVERANCE,
        coming_up.GoingOn(),
    )
    assert counts(card) == {"asked": 2, "ready": 1, "gone": 1}


async def test_a_stuck_episode_is_not_also_missing(world):
    world.show()
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), eps(1, 2), eps(1, 2), [])
    )
    for episode in (1, 2):
        world.watchlist.record_miss(MediaType.SHOW, SEVERANCE, MissReason.NOT_LISTED, (1, episode))
    world.job(JobStatus.NEEDS_ATTENTION, 1, 1)
    [card] = world.seen_by(await world.page()).needs_you
    assert counts(card) == {"asked": 2, "needs_you": 1, "not_found": 1}
    assert [m.episode for m in card.not_found] == [2]


async def test_a_queued_download_is_not_slow(world):
    job = world.job(JobStatus.DOWNLOADING, 1, 1)
    queued = transfer(job, idle=9000) | {"state": "queuedDL"}
    world.torrent.transfers.return_value = {"data": [queued]}
    [card] = (await world.page()).waiting
    assert [part.state for part in card.parts] == [PartState.WAITING]


async def test_one_of_two_stuck_copies_is_enough_to_need_you(world):
    world.job(JobStatus.NEEDS_ATTENTION, 1, 1, added_by="a")
    world.job(JobStatus.NEEDS_ATTENTION, 1, 1, added_by="b", tries=9)
    page = await world.page()
    [mine] = world.seen_by(page, Role.GENERAL, id="a").needs_you
    assert counts(mine) == {"needs_you": 1}
    [theirs] = world.seen_by(page, Role.GENERAL, id="b").waiting
    assert counts(theirs) == {"with_admin": 1}


async def test_the_rest_over_the_limit_needs_an_answer(world):
    world.show()
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), eps(1, 2, 3), eps(1, 2, 3), [])
    )
    world.ask_over_limit()
    page = await world.page()
    [card] = world.seen_by(page).needs_you
    assert counts(card) == {"asked": 3, "needs_you": 3}
    [theirs] = world.seen_by(page, Role.GENERAL).waiting
    assert counts(theirs) == {"asked": 3, "with_admin": 3}


def test_a_general_user_can_ask_for_one_title(world):
    page = coming_up.ComingUpPage(not_out={"releases": [], "undated": []})
    assert (
        coming_up.status_for(
            page, world.context.household, [], MediaType.SHOW, 1, coming_up.GoingOn()
        )
        is None
    )


def test_an_older_version_still_reads_what_is_wanted(world):
    """Going back must stay possible: its column keeps its shape."""
    world.show()
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), eps(1), eps(1, 2), [(1, 2)])
    )
    with world.watchlist._cursor() as cur:
        row = cur.execute("SELECT follow_looking_for, follow_asked FROM watchlist_item").fetchone()
        _, episodes = json.loads(row[0])
        assert episodes == [[1, 1, 1]]
        cur.execute("UPDATE watchlist_item SET follow_asked = NULL")
    [stored] = world.watchlist.looking_for().values()
    assert (stored.episodes, stored.asked) == (eps(1), None)


def test_reasons_are_kept_only_while_they_hold(world):
    miss = MediaType.SHOW, SEVERANCE, MissReason.NOT_LISTED, (1, 1)
    world.watchlist.record_miss(*miss)  # a search that ends after the title was called off
    assert world.watchlist.misses() == {}
    world.show()
    world.watchlist.record_miss(*miss)
    world.watchlist.record_submission(SEVERANCE, 1, 1, "job")
    assert world.watchlist.misses() == {}
    world.watchlist.record_miss(*miss)
    world.show()  # other options
    assert world.watchlist.misses() == {}
    world.movie(home_date=LONG_AGO)
    world.watchlist.record_miss(MediaType.MOVIE, DUNE, MissReason.NOT_LISTED)
    world.watchlist.retry_movie(DUNE)
    assert world.watchlist.misses() == {}


@pytest.mark.parametrize(
    ("asks", "ready", "expected"),
    [
        ([(1, 1)], [], {"asked": 2, "needs_you": 1, "looking_for": 1}),
        ([(1, 1)], [(1, 1), (1, 2)], {"asked": 2, "ready": 2}),
        ([(1, None)], [], {"asked": 2, "needs_you": 2}),
        ([(None, None), (1, 1)], [], {"asked": 2, "needs_you": 2}),
        ([(4, 1)], [], {"asked": 3, "needs_you": 1, "looking_for": 2}),
    ],
)
async def test_an_episode_over_the_limit_counts_once(world, asks, ready, expected):
    world.show()
    wanted = [e for e in eps(1, 2) if (e.season, e.episode) not in ready]
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), wanted, eps(1, 2), ready)
    )
    for season, episode in asks:
        world.ask_over_limit(season, episode)
    [card] = world.seen_by(await world.page()).needs_you
    assert counts(card) == expected


async def test_what_was_given_up_is_not_asked_for_from_then_on(world):
    world.show()
    world.watchlist.set_looking_for(
        SEVERANCE, LookingFor(datetime.now(UTC), eps(1, 2), eps(1, 2), [])
    )
    world.watchlist.ignore_episodes(SEVERANCE, [(1, 1)])
    [stored] = world.watchlist.looking_for().values()
    assert (stored.episodes, stored.asked) == (eps(2), eps(2))


def test_a_found_copy_ends_the_reason_of_that_episode_only(world):
    world.show()
    for episode in (1, 2):
        world.watchlist.record_miss(MediaType.SHOW, SEVERANCE, MissReason.NOT_LISTED, (1, episode))
    world.watchlist.forget_miss(MediaType.SHOW, SEVERANCE, (1, 1))
    assert list(world.watchlist.misses()[MediaType.SHOW, SEVERANCE]) == [(1, 2)]

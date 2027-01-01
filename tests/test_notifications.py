"""The notification centre: which updates it holds, and which are new."""

from datetime import UTC, date, datetime, timedelta

import pytest
from medialab_contracts import (
    Episode,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    MediaType,
    MovieAvailability,
    MovieFollowRequest,
    NoticeDetail,
    Season,
    SeriesEpisodesResponse,
    TitleDetail,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import releases as reader
from medialab_orchestrator.store import JobStore
from medialab_orchestrator.store.notices import NoticeStore
from medialab_orchestrator.store.notifications import RETENTION, NotificationStore

URL = "/api/v1/notifications"
DUNE, SILO = 438631, 125988
DAY = date(2027, 3, 1)


@pytest.fixture(params=list(NoticeDetail))
def detail(request, mocker) -> NoticeDetail:
    mocker.patch.object(config, "media_notice_detail", request.param)
    return request.param


@pytest.fixture
def finish(store, notices):
    def finish(title: str | None = "Dune", tmdb_id: int = DUNE, **fields) -> str:
        job = store.create_job(
            release_name="Dune.2021.1080p", media_type=MediaType.MOVIE, tmdb_id=tmdb_id, **fields
        )
        store.update_job(job.id, resolved_title=title)
        notices.finish_job(job.id, NoticeDetail.OFF)
        return job.id

    return finish


@pytest.fixture
def listing(app_client, torrent_client):
    torrent_client.title_detail.return_value = TitleDetail(
        media_type=MediaType.MOVIE, tmdb_id=DUNE, title="Dune", poster_path="/dune.jpg"
    )
    return lambda: app_client.get(URL).json()["notifications"]


@pytest.mark.parametrize("level", list(FollowLevel))
async def test_every_level_and_message_setting_gets_all_updates(
    context, watchlist, torrent_client, notifications, mocker, detail, level
):
    clock = mocker.patch.object(reader, "local_now")
    clock.return_value = datetime(DAY.year, DAY.month, DAY.day, reader.DAILY_READING_HOUR)
    watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune", poster_path="/d.jpg"))
    watchlist.follow_movie(DUNE, MovieFollowRequest(level=level))
    watchlist.add(MediaType.SHOW, SILO, WatchlistAddRequest(title="Silo"))
    start = FollowStart(mode=FollowStartMode.NEW_ONLY)
    watchlist.follow(SILO, FollowRequest(start=start, level=level))
    tomorrow = DAY + timedelta(days=1)
    torrent_client.movie_availability.return_value = MovieAvailability(home_date=tomorrow)
    torrent_client.series_episodes.return_value = SeriesEpisodesResponse(
        tmdb_id=SILO,
        seasons=[Season(season=4)],
        episodes=[Episode(season=4, episode=1, air_date=tomorrow)],
        status="Returning Series",
    )
    await context.releases.tick()
    assert notifications.list() == []
    clock.return_value += timedelta(days=1)
    await context.releases.tick()
    await context.releases.tick()
    found = {n.text: n for n in notifications.list()}
    assert {text: n.kind.value for text, n in found.items()} == {
        "Dune is out at home.": "out_at_home",
        "Silo: season 4 starts today, 2 March.": "season_starts",
    }
    movie = found["Dune is out at home."]
    assert (movie.media_type, movie.tmdb_id, movie.title) == (MediaType.MOVIE, DUNE, "Dune")
    assert movie.poster_path == "/d.jpg"


def test_a_finished_download_is_there_without_anyone_on_discord(finish, listing):
    finish()
    [ready] = listing()
    assert (ready["kind"], ready["text"]) == ("ready", "Dune is ready to watch")
    assert (ready["tmdb_id"], ready["poster_path"]) == (DUNE, "/dune.jpg")
    assert ready["is_new"]


def test_a_job_that_finishes_again_is_one_update(finish, notices, listing):
    job_id = finish()
    notices.finish_job(job_id, NoticeDetail.FULL)
    assert len(listing()) == 1


def test_a_download_medialab_did_not_start_has_no_title_to_open(finish, listing, torrent_client):
    finish(title=None, tmdb_id=0)
    [ready] = listing()
    assert (ready["title"], ready["tmdb_id"]) == ("Dune.2021.1080p", None)
    torrent_client.title_detail.assert_not_awaited()


def test_a_poster_is_looked_up_once(finish, listing, torrent_client):
    finish()
    finish()
    listing()
    assert [n["poster_path"] for n in listing()] == ["/dune.jpg"] * 2
    torrent_client.title_detail.assert_awaited_once_with(MediaType.MOVIE, DUNE)


def test_without_posters_the_updates_are_still_listed(finish, listing, torrent_client):
    finish()
    torrent_client.title_detail.side_effect = AppException(
        status_code=503, code=ErrorCode.TMDB_UNAVAILABLE, detail="down"
    )
    assert [n["poster_path"] for n in listing()] == [None]
    torrent_client.title_detail.side_effect = ValueError("not what was expected")
    assert [n["poster_path"] for n in listing()] == [None]


def test_a_title_without_a_poster_is_not_looked_up_again(finish, listing, torrent_client):
    finish()
    torrent_client.title_detail.return_value = torrent_client.title_detail.return_value.model_copy(
        update={"poster_path": None}
    )
    assert [n["poster_path"] for n in listing() + listing()] == [None, None]
    torrent_client.title_detail.assert_awaited_once()


def test_seen_up_to_the_newest_shown_leaves_later_ones_new(finish, listing, app_client):
    finish()
    finish()
    shown = listing()[0]["id"]
    finish()
    assert app_client.get(f"{URL}/count").json() == {"new": 3}
    assert app_client.post(f"{URL}/seen", json={"up_to": shown}).status_code == 204
    assert [n["is_new"] for n in listing()] == [True, False, False]
    app_client.post(f"{URL}/seen", json={"up_to": 0})
    assert app_client.get(f"{URL}/count").json() == {"new": 1}


def test_seen_cannot_reach_updates_to_come(finish, app_client):
    finish()
    app_client.post(f"{URL}/seen", json={"up_to": 10**9})
    finish()
    assert app_client.get(f"{URL}/count").json() == {"new": 1}


def test_old_updates_go(finish, store, listing, app_client):
    finish()
    old = (datetime.now(UTC) - RETENTION - timedelta(days=1)).isoformat(timespec="seconds")
    with store.transaction() as cur:
        cur.execute("UPDATE notification SET created_at = ?", (old,))
    assert listing() == []
    assert app_client.get(f"{URL}/count").json() == {"new": 0}
    finish()
    with store.transaction() as cur:
        assert cur.execute("SELECT COUNT(*) FROM notification").fetchone()[0] == 1


def test_updates_and_what_was_seen_outlive_a_restart(tmp_path):
    db = str(tmp_path / "jobs.db")
    jobs = JobStore(db_path=db)
    job = jobs.create_job(release_name="Dune", media_type=MediaType.MOVIE, tmdb_id=DUNE)
    kept = NotificationStore(jobs)
    NoticeStore(jobs, kept).finish_job(job.id, NoticeDetail.OFF)
    kept.mark_seen(kept.list()[0].id)
    [again] = NotificationStore(JobStore(db_path=db)).list()
    assert (again.text, again.is_new) == ("Dune is ready to watch", False)


def test_a_job_that_does_not_finish_leaves_no_update(finish, store, notices, notifications, mocker):
    job = store.create_job(release_name="Dune", media_type=MediaType.MOVIE, tmdb_id=DUNE)
    mocker.patch.object(notices, "_add_line", side_effect=RuntimeError("disk full"))
    with pytest.raises(RuntimeError):
        notices.finish_job(job.id, NoticeDetail.FULL)
    assert notifications.list() == []


@pytest.mark.parametrize(("method", "path"), [("get", ""), ("get", "/count"), ("post", "/seen")])
def test_routes_need_the_key(unauthed_client, method, path):
    assert getattr(unauthed_client, method)(f"{URL}{path}").status_code == 403


@pytest.fixture
def episode(store, notices, mocker):
    """An episode that is ready so many hours after the start."""
    start = datetime.now(UTC) - timedelta(days=10)

    def ready(number: int | None, hours: float, season: int = 6, tmdb_id: int = SILO) -> str:
        job = store.create_job(
            release_name="Silo", media_type=MediaType.SHOW, tmdb_id=tmdb_id, season=season,
            episode=number,
        )  # fmt: skip
        store.update_job(job.id, resolved_title="Silo")
        notices.finish_job(job.id, NoticeDetail.OFF)
        with store.transaction() as cur:
            cur.execute(
                "UPDATE notification SET created_at = ? WHERE source = ?",
                ((start + timedelta(hours=hours)).isoformat(timespec="seconds"), job.id),
            )
        return job.id

    return ready


def _episodes(line: dict) -> list[int]:
    return [part["episode"] for part in line["parts"]]


def test_episodes_of_a_season_are_one_line_counted_from_the_last(episode, listing, app_client):
    for number, hours in ((1, 0), (2, 23), (3, 46), (4, 71)):
        episode(number, hours)
    later, earlier = listing()
    assert _episodes(earlier) == [3, 2, 1] and _episodes(later) == []
    assert earlier["text"] == "Silo Season 6: 3 episodes are ready to watch"
    assert later["text"] == "Silo Season 6 Episode 4 is ready to watch"
    assert earlier["id"] == earlier["parts"][0]["id"]
    assert app_client.get(f"{URL}/count").json() == {"new": 2}


def test_what_stands_by_itself(episode, finish, listing):
    episode(1, 0)
    episode(1, 1, season=7)
    episode(1, 2, tmdb_id=DUNE)
    episode(None, 3)
    finish()
    assert [_episodes(line) for line in listing()] == [[]] * 5


def test_an_episode_that_came_again_counts_once(episode, listing):
    episode(1, 0)
    episode(1, 1)
    (line,) = listing()
    assert line["text"] == "Silo Season 6 Episode 1 is ready to watch" and not line["parts"]
    episode(2, 2)
    assert _episodes(listing()[0]) == [2, 1]


def test_a_line_is_new_again_with_the_next_episode(episode, listing, app_client):
    episode(1, 0)
    episode(2, 1)
    app_client.post(f"{URL}/seen", json={"up_to": listing()[0]["id"]})
    assert app_client.get(f"{URL}/count").json() == {"new": 0}
    episode(3, 2)
    episode(4, 3)
    (line,) = listing()
    assert line["is_new"] and [part["is_new"] for part in line["parts"]] == [
        True,
        True,
        False,
        False,
    ]
    assert app_client.get(f"{URL}/count").json() == {"new": 1}

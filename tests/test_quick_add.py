"""Adding with one tap: answered at once, searched for behind it, taken back."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from household_helpers import ALEX, DUNE, SAM, SHOW, found
from medialab_contracts import (
    Episode,
    FollowStartMode,
    LimitReason,
    MediaType,
    MissReason,
    Role,
    Season,
    SeriesEpisodesResponse,
    TitleDetail,
)

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import quick_add
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.quick_add import (
    SEARCH_AGAIN_AFTER,
    UNDO_WITHIN,
    QuickAdds,
    Receipt,
)
from medialab_orchestrator.store import JobStatus
from medialab_orchestrator.store.limit_requests import LimitRequest

OUT = date(2020, 1, 1)
LATER = date(2100, 1, 1)
E1 = {"season": 2, "episode": 1}
NOTHING = {"is_removed": False, "downloads": 0}


def url(media_type: str = "show", tmdb_id: int = SHOW) -> str:
    return f"/titles/{media_type}/{tmdb_id}/add"


@pytest.fixture
def show(home, mocker):
    """Three episodes of season 2 are out, a fourth is not."""
    home.torrent.series_episodes.return_value = SeriesEpisodesResponse(
        tmdb_id=SHOW,
        status="Ended",
        seasons=[Season(season=2, name="Season 2", episode_count=4)],
        episodes=[
            Episode(season=2, episode=n, title=f"E{n}", air_date=OUT if n < 4 else LATER)
            for n in range(1, 5)
        ],
    )
    home.torrent.tmdb_detail.return_value = {
        "data": {"name": "Severance", "first_air_date": "2022-02-18"}
    }
    home.torrent.title_detail.side_effect = lambda media_type, tmdb_id: TitleDetail(
        media_type=media_type, tmdb_id=tmdb_id, title="Severance", year="2022", poster_path="/s.jpg"
    )
    # The tests decide when it looks.
    mocker.patch.object(home.quick_adds, "wake")
    home.torrent.transfers.return_value = {"is_connected": True, "transfers": []}
    hashes = iter(f"{n:040x}" for n in range(1, 50))
    home.torrent.download.side_effect = lambda *_, **__: {"torrent_hash": next(hashes)}
    mocker.patch(
        "medialab_orchestrator.services.shows.library_episode_keys",
        mocker.AsyncMock(return_value=set()),
    )
    return home


@pytest.fixture
def finds_episodes(show):
    """A copy of each episode, and none of a whole season."""
    numbers = iter(range(1, 50))

    async def pick(*_, episode=None, on_miss=None, **__):
        if episode is None:
            if on_miss:
                on_miss(MissReason.NOT_LISTED)
            return None
        copy = found(1)
        return copy | {"fileName": f"S02E{episode}", "fileUrl": f"magnet:{next(numbers)}"}

    show.torrent.pick_torrent.side_effect = pick
    return show


def look(home) -> None:
    asyncio.run(home.quick_adds.look())


def scopes(home) -> list[tuple[int | None, int | None]]:
    return sorted(
        (job.season, job.episode)
        for job in home.store.list_jobs()
        if job.status not in (JobStatus.DELETED, JobStatus.DISMISSED)
    )


def wishes(home) -> list[tuple[int, int | None]]:
    return [(w.season, w.episode) for w in home.quick_adds.wishes.all()]


def card(call, who=SAM) -> dict | None:
    response = call(who, "GET", f"/titles/show/{SHOW}/status")
    return response.json() if response.is_success else None


def test_several_are_written_down_and_then_looked_for(call, finds_episodes):
    home = finds_episodes
    for episode in (1, 3, 1):
        assert call(SAM, "POST", url(), params={"season": 2, "episode": episode}).is_success
    home.torrent.pick_torrent.assert_not_awaited()
    assert wishes(home) == [(2, 1), (2, 3)]
    found_card = card(call)
    assert (found_card["title"], found_card["looking_for"]) == ("Severance", 2)
    assert found_card["added_by"]["name"] == "Sam"
    look(home)
    assert scopes(home) == [(2, 1), (2, 3)] and wishes(home) == []


def test_the_show_page_says_what_was_asked_for(call, show):
    call(ALEX, "POST", url(), params={"season": 2, "episode": 3})
    episodes = call(ALEX, "GET", f"/shows/{SHOW}").json()["episodes"]
    assert [e["episode"] for e in episodes if e["is_asked"]] == [3]


def test_a_season_goes_on_episode_by_episode(call, finds_episodes):
    call(SAM, "POST", url(), params={"season": 2})
    look(finds_episodes)
    assert scopes(finds_episodes) == [(2, 1), (2, 2), (2, 3)]
    assert wishes(finds_episodes) == []


def test_a_season_that_is_partly_there_is_not_fetched_whole(call, show, mocker):
    mocker.patch(
        "medialab_orchestrator.services.shows.library_episode_keys",
        mocker.AsyncMock(return_value={(2, 1)}),
    )
    show.torrent.pick_torrent.return_value = None
    call(SAM, "POST", url(), params={"season": 2})
    look(show)
    asked = {c.kwargs["episode"] for c in show.torrent.pick_torrent.await_args_list}
    assert asked == {2, 3}


def test_no_copy_is_told_and_looked_for_again(call, show, store):
    async def pick(*_, on_miss=None, **__):
        if on_miss:
            on_miss(MissReason.FEW_SHARERS)

    show.torrent.pick_torrent.side_effect = pick
    call(SAM, "POST", url(), params={"season": 2, "episode": 1})
    look(show)
    (missed,) = card(call)["not_found"]
    assert (missed["season"], missed["episode"], missed["reason"]) == (2, 1, "few_sharers")
    searches = show.torrent.pick_torrent.await_count
    look(show)
    assert show.torrent.pick_torrent.await_count == searches
    with store.transaction() as cur:
        before = datetime.now(UTC) - SEARCH_AGAIN_AFTER
        cur.execute("UPDATE wish SET searched_at = ?", (before.isoformat(),))
    look(show)
    assert show.torrent.pick_torrent.await_count > searches


def test_only_a_lower_resolution_waits_for_an_admin_to_choose(call, show):
    async def pick(*_, fallback, **__):
        return found(1) | {"resolution": "480p"} if fallback else None

    show.torrent.pick_torrent.side_effect = pick
    call(SAM, "POST", url(), params={"season": 2, "episode": 1})
    look(show)
    assert card(call)["not_found"][0]["reason"] == "other_quality" and scopes(show) == []


def test_what_is_there_is_not_looked_for(call, show):
    show.store.create_job(
        release_name="S02E01", media_type=MediaType.SHOW, tmdb_id=SHOW, season=2, episode=1
    )
    call(SAM, "POST", url(), params={"season": 2, "episode": 1})
    look(show)
    show.torrent.pick_torrent.assert_not_awaited()
    assert wishes(show) == []


def test_a_show_gets_no_more_downloads_than_it_may(call, finds_episodes, mocker):
    mocker.patch("medialab_orchestrator.services.follow.config.follow_max_submissions_per_tick", 2)
    call(SAM, "POST", url(), params={"season": 2})
    look(finds_episodes)
    assert scopes(finds_episodes) == [(2, 1), (2, 2)] and wishes(finds_episodes) == [(2, 3)]


def test_one_failure_does_not_stop_the_others(call, finds_episodes):
    home = finds_episodes
    pick = home.torrent.pick_torrent.side_effect

    async def fails_once(*args, episode=None, **more):
        if episode == 1:
            raise AppException(
                status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
            )
        return await pick(*args, episode=episode, **more)

    home.torrent.pick_torrent.side_effect = fails_once
    for episode in (1, 2):
        call(SAM, "POST", url(), params={"season": 2, "episode": episode})
    look(home)
    assert scopes(home) == [(2, 2)] and wishes(home) == [(2, 1)]


@pytest.mark.parametrize("is_searched", [False, True])
def test_undo_takes_back_only_that(call, finds_episodes, is_searched):
    home = finds_episodes
    for episode in (1, 2):
        call(SAM, "POST", url(), params={"season": 2, "episode": episode})
    if is_searched:
        look(home)
    assert call(SAM, "DELETE", url(), params={"season": 2, "episode": 1}).is_success
    look(home)
    assert scopes(home) == [(2, 2)] and wishes(home) == []


def test_undo_during_the_search(call, finds_episodes):
    home = finds_episodes
    pick = home.torrent.pick_torrent.side_effect

    async def undone_meanwhile(*args, **more):
        await quick_add.undo(
            home, Asker(id=SAM, role=Role.ADMIN), MediaType.SHOW, SHOW, season=2, episode=1
        )
        return await pick(*args, **more)

    home.torrent.pick_torrent.side_effect = undone_meanwhile
    call(SAM, "POST", url(), params={"season": 2, "episode": 1})
    look(home)
    assert scopes(home) == [] and wishes(home) == []


def test_undo_of_a_season_that_became_its_episodes(call, finds_episodes):
    call(SAM, "POST", url(), params={"season": 2})
    look(finds_episodes)
    result = call(SAM, "DELETE", url(), params={"season": 2}).json()
    assert result["downloads"] == 3 and scopes(finds_episodes) == []


def test_undo_leaves_what_others_added_and_what_is_older(call, finds_episodes, store):
    home = finds_episodes
    call(SAM, "POST", url(), params={"season": 2, "episode": 1})
    look(home)
    call(ALEX, "DELETE", url(), params={"season": 2, "episode": 1})
    assert scopes(home) == [(2, 1)]
    with store.transaction() as cur:
        before = datetime.now(UTC) - UNDO_WITHIN - timedelta(seconds=5)
        cur.execute("UPDATE pipeline_job SET created_at = ?", (before.isoformat(),))
    home.quick_adds.receipts = dict.fromkeys(
        home.quick_adds.receipts, Receipt(at=before, there=frozenset())
    )
    call(SAM, "DELETE", url(), params={"season": 2, "episode": 1})
    assert scopes(home) == [(2, 1)]


@pytest.mark.parametrize("who", [SAM, ALEX])
def test_a_movie_and_a_show_go_on_the_list(call, show, watchlist, who):
    assert call(who, "POST", url("movie", DUNE)).is_success
    assert call(who, "POST", url()).is_success
    movie, series = watchlist.get(MediaType.MOVIE, DUNE), watchlist.get(MediaType.SHOW, SHOW)
    assert movie.movie and not movie.movie.paused and movie.added_by.id == who
    assert series.follow.start.mode is FollowStartMode.BEGINNING and series.follow.new_episodes
    assert series.poster_path == "/s.jpg"
    for media_type, tmdb_id in (("movie", DUNE), ("show", SHOW)):
        assert call(who, "DELETE", url(media_type, tmdb_id)).json()["is_removed"]
    assert watchlist.list() == []


def test_adding_again_changes_nothing_and_undo_by_another_does_too(call, show, watchlist):
    call(SAM, "POST", url())
    assert call(ALEX, "POST", url()).is_success
    assert watchlist.get(MediaType.SHOW, SHOW).added_by.id == SAM
    assert call(ALEX, "DELETE", url()).json() == NOTHING
    assert watchlist.get(MediaType.SHOW, SHOW) is not None


def test_what_was_on_the_list_is_not_theirs_to_undo(call, show, watchlist):
    call(SAM, "POST", url("movie", DUNE))
    watchlist.set_paused(MediaType.MOVIE, DUNE, True)
    show.quick_adds.receipts.clear()
    assert call(SAM, "POST", url("movie", DUNE)).json() == {"can_undo": False}
    assert not watchlist.get(MediaType.MOVIE, DUNE).movie.paused
    assert call(SAM, "DELETE", url("movie", DUNE)).json() == NOTHING
    assert not watchlist.get(MediaType.MOVIE, DUNE).movie.paused


def test_undo_never_takes_what_another_person_asked_for(call, finds_episodes):
    home = finds_episodes
    assert call(ALEX, "POST", url(), params=E1).json() == {"can_undo": True}
    assert call(SAM, "POST", url(), params=E1).json() == {"can_undo": False}
    assert call(SAM, "DELETE", url(), params=E1).json() == NOTHING
    look(home)
    assert call(SAM, "POST", url(), params={"season": 2}).json() == {"can_undo": True}
    call(SAM, "DELETE", url(), params={"season": 2})
    assert scopes(home) == [(2, 1)] and wishes(home) == []


def test_undo_of_a_show_leaves_an_episode_asked_for_before(call, finds_episodes, watchlist):
    call(SAM, "POST", url(), params=E1)
    look(finds_episodes)
    call(SAM, "POST", url())
    assert call(SAM, "DELETE", url()).json()["is_removed"]
    assert scopes(finds_episodes) == [(2, 1)] and watchlist.list() == []


def test_a_refused_download_leaves_one_item_and_no_more_tries(call, finds_episodes):
    home = finds_episodes
    home.torrent.download.side_effect = AppException(
        status_code=403, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="VPN is not bound"
    )
    for episode in (1, 2):
        call(SAM, "POST", url(), params={"season": 2, "episode": episode})
    for _ in range(3):
        look(home)
    assert [job.status for job in home.store.list_jobs()] == [JobStatus.NEEDS_ATTENTION]
    assert wishes(home) == [(2, 2)]


def test_over_the_limit_waits_for_an_admin_and_can_be_undone(call, finds_episodes, mocker):
    home = finds_episodes
    mocker.patch.object(home.limits, "passed_by", mocker.AsyncMock(return_value=LimitReason.SIZE))
    call(ALEX, "POST", url(), params={"season": 2})
    look(home)
    requests = home.limits.requests
    assert [(r.season, r.episode) for r in requests.all()] == [(2, 1), (2, 2), (2, 3)]
    assert scopes(home) == [] and wishes(home) == []
    episodes = call(ALEX, "GET", f"/shows/{SHOW}").json()["episodes"]
    assert [e["episode"] for e in episodes if e["is_asked"]] == [1, 2, 3]
    assert call(ALEX, "DELETE", url(), params={"season": 2}).json()["is_removed"]
    assert requests.all() == []


def test_a_general_user_gets_a_lower_resolution_at_once(call, show):
    async def pick(*_, fallback, **__):
        return found(1) | {"resolution": "480p"} if fallback else None

    show.torrent.pick_torrent.side_effect = pick
    call(ALEX, "POST", url(), params=E1)
    look(show)
    assert scopes(show) == [(2, 1)]


def test_what_is_wrong_with_one_release_does_not_rest_the_show(call, finds_episodes):
    home = finds_episodes
    start = home.torrent.download.side_effect
    refused = AppException(
        status_code=409, code=ErrorCode.ALREADY_DOWNLOADED, detail="another job has it"
    )
    answers = iter([refused])

    def first_is_refused(*args, **more):
        if (answer := next(answers, None)) is not None:
            raise answer
        return start(*args, **more)

    home.torrent.download.side_effect = first_is_refused
    call(SAM, "POST", url(), params={"season": 2})
    look(home)
    assert scopes(home) == [(2, 1), (2, 2), (2, 3)] and wishes(home) == []


def test_undo_after_a_cancel_works_again(call, show):
    call(SAM, "POST", url(), params={"season": 2})
    call(SAM, "DELETE", f"/coming-up/show/{SHOW}")
    assert call(SAM, "POST", url(), params=E1).json() == {"can_undo": True}
    assert call(SAM, "DELETE", url(), params=E1).json()["is_removed"]
    assert wishes(show) == []


@pytest.mark.parametrize("wider", [{"season": 2}, {}])
def test_undoing_an_episode_and_then_the_rest_leaves_nothing(
    call, finds_episodes, watchlist, wider
):
    call(SAM, "POST", url(), params=E1)
    call(SAM, "POST", url(), params=wider)
    call(SAM, "DELETE", url(), params=E1)
    assert call(SAM, "DELETE", url(), params=wider).json()["is_removed"]
    look(finds_episodes)
    assert scopes(finds_episodes) == [] and wishes(finds_episodes) == []
    assert watchlist.list() == []


@pytest.mark.parametrize("added", [E1, {"season": 2}])
def test_undo_takes_the_new_download_of_a_stuck_episode(call, finds_episodes, store, added):
    home = finds_episodes
    stuck = store.create_job(
        release_name="old", media_type=MediaType.SHOW, tmdb_id=SHOW, season=2, episode=1
    )
    store.update_job(stuck.id, status=JobStatus.NEEDS_ATTENTION)
    assert call(SAM, "POST", url(), params=added).json() == {"can_undo": True}
    look(home)
    assert len(scopes(home)) > 1
    call(SAM, "DELETE", url(), params=added)
    assert not [j for j in store.list_jobs() if j.status is JobStatus.DOWNLOAD_SUBMITTED]


def test_undoing_a_season_that_became_episodes_and_then_the_show(
    call, finds_episodes, store, watchlist
):
    home = finds_episodes
    call(SAM, "POST", url(), params={"season": 2})
    look(home)
    call(SAM, "POST", url())
    call(SAM, "DELETE", url(), params={"season": 2})
    for episode in (1, 2, 3):
        store.create_job(
            release_name=f"again {episode}",
            media_type=MediaType.SHOW,
            tmdb_id=SHOW,
            season=2,
            episode=episode,
            added_by=SAM,
        )
    assert call(SAM, "DELETE", url()).json()["downloads"] == 3
    assert scopes(home) == [] and watchlist.list() == []


def test_undo_keeps_a_request_that_was_there_before(call, finds_episodes, mocker):
    home = finds_episodes
    mocker.patch.object(home.limits, "passed_by", mocker.AsyncMock(return_value=LimitReason.SIZE))
    call(ALEX, "POST", url(), params=E1)
    look(home)
    assert call(ALEX, "POST", url(), params=E1).json() == {"can_undo": False}
    call(ALEX, "POST", url(), params={"season": 2})
    look(home)
    call(ALEX, "DELETE", url(), params={"season": 2})
    assert [(r.season, r.episode) for r in home.limits.requests.all()] == [(2, 1)]


def test_the_rest_of_a_show_over_the_limit_marks_no_episode(call, show):
    show.limits.requests.ask(
        LimitRequest(
            media_type=MediaType.SHOW,
            tmdb_id=SHOW,
            season=None,
            episode=None,
            is_listed=True,
            title="Severance",
            year=2022,
            owner_id=ALEX,
            reason=LimitReason.SIZE,
            size_bytes=1,
        )
    )
    episodes = call(ALEX, "GET", f"/shows/{SHOW}").json()["episodes"]
    assert not any(e["is_asked"] for e in episodes)


def test_a_new_tap_ends_the_rest(call, finds_episodes, mocker):
    home = finds_episodes
    mocker.stop(home.quick_adds.wake)
    start = home.torrent.download.side_effect
    home.torrent.download.side_effect = AppException(
        status_code=403, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="VPN is not bound"
    )
    call(SAM, "POST", url(), params={"season": 2, "episode": 2})
    look(home)
    home.torrent.download.side_effect = start
    call(SAM, "POST", url(), params={"season": 2, "episode": 3})
    look(home)
    assert wishes(home) == []


def test_what_was_asked_for_before_a_restart_is_still_looked_for(call, finds_episodes):
    home = finds_episodes
    call(SAM, "POST", url(), params=E1)
    asyncio.run(QuickAdds(home).look())
    assert scopes(home) == [(2, 1)] and wishes(home) == []


def test_a_show_without_a_free_place_is_read_once_a_look(call, finds_episodes, mocker):
    mocker.patch("medialab_orchestrator.services.follow.config.follow_max_submissions_per_tick", 1)
    call(SAM, "POST", url(), params={"season": 2})
    look(finds_episodes)
    finds_episodes.torrent.series_episodes.reset_mock()
    finds_episodes.torrent.transfers.reset_mock()
    look(finds_episodes)
    finds_episodes.torrent.series_episodes.assert_not_awaited()
    assert finds_episodes.torrent.transfers.await_count <= 1


def test_one_that_is_not_out_yet_stays(call, show):
    call(SAM, "POST", url(), params={"season": 2, "episode": 4})
    look(show)
    show.torrent.pick_torrent.assert_not_awaited()
    assert wishes(show) == [(2, 4)]


def test_one_started_by_hand_during_the_search_is_not_started_twice(call, finds_episodes):
    home = finds_episodes
    pick = home.torrent.pick_torrent.side_effect

    async def started_meanwhile(*args, **more):
        home.store.create_job(
            release_name="S02E01", media_type=MediaType.SHOW, tmdb_id=SHOW, season=2, episode=1
        )
        return await pick(*args, **more)

    home.torrent.pick_torrent.side_effect = started_meanwhile
    call(SAM, "POST", url(), params=E1)
    look(home)
    home.torrent.download.assert_not_awaited()
    look(home)
    assert wishes(home) == []


def test_an_episode_missing_from_an_old_season_download_is_looked_for(call, show, store):
    job = show.store.create_job(
        release_name="S02", media_type=MediaType.SHOW, tmdb_id=SHOW, season=2
    )
    store.update_job(job.id, status=JobStatus.DONE)
    call(SAM, "POST", url(), params={"season": 2, "episode": 3})
    assert card(call)["looking_for"] == 1


def test_cancel_takes_the_wishes_along(call, show):
    call(SAM, "POST", url(), params={"season": 2, "episode": 1})
    call(ALEX, "DELETE", f"/coming-up/show/{SHOW}")
    assert wishes(show) == [(2, 1)]
    assert call(SAM, "DELETE", f"/coming-up/show/{SHOW}").json()["is_removed"]
    assert wishes(show) == []


@pytest.mark.parametrize(
    ("media_type", "params"), [("movie", {"season": 1}), ("show", {"episode": 1})]
)
def test_a_scope_that_makes_no_sense(call, show, media_type, params):
    assert call(SAM, "POST", url(media_type), params=params).status_code == 422


async def test_the_loop_goes_on_after_a_failure(show, mocker):
    looks = mocker.patch.object(show.quick_adds, "look", side_effect=[ValueError, None])
    mocker.patch.object(quick_add, "LOOK_EVERY_SECONDS", 0.001)
    task = asyncio.create_task(show.quick_adds.run())
    while looks.await_count < 2:
        await asyncio.sleep(0.001)
    task.cancel()

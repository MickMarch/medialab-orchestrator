"""Looking for other copies with lower quality or fewer sharers, and getting them."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from household_helpers import ALEX, SAM, SHOW
from medialab_contracts import (
    EpisodeKey,
    MediaType,
    MissReason,
    OptionsSearchRequest,
    Role,
    SearchOption,
)
from test_attention import follow_show, show_job

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import group_answers
from medialab_orchestrator.services.household import EMERGENCY, Asker
from medialab_orchestrator.services.options_search import FOUND_FOR
from medialab_orchestrator.store import JobStatus
from medialab_orchestrator.store.watchlist import LookingFor, WantedEpisode
from medialab_orchestrator.store.wishes import Wish

TITLE = (MediaType.SHOW, SHOW)
LOWER = [SearchOption.LOWER_QUALITY]
PATH = f"/titles/show/{SHOW}/search"


def copy(name="Severance.S02E01.480p", resolution="Other", seeders=12) -> dict:
    return {
        "fileUrl": f"magnet:?xt=urn:btih:{abs(hash(name)):040x}"[:60],
        "fileName": name,
        "fileSize": 300_000_000,
        "nbSeeders": seeders,
        "resolution": resolution,
    }


@pytest.fixture(autouse=True)
def copies(home, finds, monkeypatch):
    monkeypatch.setattr(group_answers, "STEP_EVERY_SECONDS", 0)
    finds(5)
    home.torrent.pick_torrent.side_effect = lambda *_, **more: copy(
        f"Severance.S{more['season']}E{more['episode']}.480p"
    )
    hashes = (f"{n:040x}" for n in range(100, 200))
    home.torrent.download.side_effect = lambda *_, **__: {"torrent_hash": next(hashes)}
    return home


@pytest.fixture
def missing(home):
    """Episodes 1 and 2 of a show that Auto-download fetches were not found."""
    follow_show(home)
    wanted = [WantedEpisode(1, n, 1) for n in (1, 2)]
    home.watchlist.set_looking_for(SHOW, LookingFor(datetime.now(UTC), wanted, wanted, []))
    for n in (1, 2):
        home.watchlist.record_miss(*TITLE, MissReason.FEW_SHARERS, (1, n))
    return [EpisodeKey(season=1, episode=n) for n in (1, 2)]


async def look(home, *, jobs=(), episodes=(), options=None) -> None:
    request = OptionsSearchRequest(
        item_ids=[f"job-{job.id}" for job in jobs],
        episodes=list(episodes),
        options=options or LOWER,
    )
    await home.options_search.start(EMERGENCY, TITLE, request)
    await home.options_search._search.task


def search_id(home) -> str:
    return home.options_search._search.state.id


async def get(home) -> str:
    await home.options_search.accept(EMERGENCY, TITLE, search_id(home))
    await asyncio.gather(*home.group_answers._tasks)
    return home.group_answers.seen_by(EMERGENCY)[TITLE].text


def state_of(home, asker=EMERGENCY):
    return home.options_search.seen_by(asker).get(TITLE)


@pytest.mark.parametrize(
    ("options", "asked"),
    [
        (LOWER, (True, False)),
        ([SearchOption.FEWER_SHARERS], (False, True)),
        (list(SearchOption), (True, True)),
    ],
)
async def test_it_only_looks(home, options, asked):
    job = show_job(home, episode=1)
    await look(home, jobs=[job], options=options)
    more = home.torrent.pick_torrent.await_args.kwargs
    assert (more["lower_quality"], more["any_seeders"]) == asked
    assert job.torrent_hash in more["exclude"]
    [found] = state_of(home).found
    assert (found.season, found.episode, found.seeders, found.resolution) == (2, 1, 12, None)
    state = state_of(home)
    assert state.text == "Other copies found for 1 of 1"
    assert state.details.startswith("0.3 GB: 1 in lower quality. Search sites")
    assert home.store.get_job_by_id(job.id).status is JobStatus.NEEDS_ATTENTION
    home.torrent.download.assert_not_awaited()


async def test_what_was_found_takes_the_place_of_the_stuck_one(home):
    jobs = [show_job(home, episode=n, torrent_hash=f"{n}" * 40) for n in (1, 2)]
    await look(home, jobs=jobs)
    assert await get(home) == "Another copy is on its way: 2 of 2."
    newest = {j.episode: j for j in reversed(home.store.list_jobs_for_title(*TITLE))}
    assert all(newest[n].id != jobs[n - 1].id and newest[n].added_by == ALEX for n in (1, 2))
    assert state_of(home) is None


async def test_what_was_never_found(home, missing):
    await look(home, episodes=missing)
    assert await get(home) == "Another copy is on its way: 2 of 2."
    jobs = home.store.list_jobs_for_title(*TITLE)
    assert {(j.season, j.episode, j.added_by) for j in jobs} == {(1, 1, ALEX), (1, 2, ALEX)}
    assert set(home.watchlist.submissions(SHOW)) == {(1, 1), (1, 2)}


async def test_one_that_came_meanwhile_is_not_fetched_twice(home, missing):
    await look(home, episodes=missing)
    other = show_job(home, season=1, episode=1)
    home.store.update_job(other.id, status=JobStatus.DOWNLOADING)
    assert "1 of 2. 1: Already on its way" in await get(home)


async def test_a_stuck_one_that_recovered_is_left_alone(home):
    job = show_job(home, episode=1)
    await look(home, jobs=[job])
    home.store.update_job(job.id, status=JobStatus.DOWNLOADING)
    assert "0 of 1" in await get(home)
    assert home.store.get_job_by_id(job.id).status is JobStatus.DOWNLOADING
    home.torrent.download.assert_not_awaited()


async def test_nothing_is_deleted_without_a_vpn(home):
    await look(home, jobs=[show_job(home, episode=1)])
    home.torrent.vpn_bound.return_value = False
    with pytest.raises(AppException, match="no VPN"):
        await home.options_search.accept(EMERGENCY, TITLE, search_id(home))
    assert state_of(home) is not None


async def test_a_title_that_left_the_list_gets_nothing(home, missing):
    await look(home, episodes=missing)
    home.watchlist.remove(MediaType.SHOW, SHOW)
    assert "0 of 2" in await get(home)
    home.torrent.download.assert_not_awaited()


async def test_one_search_that_fails_leaves_the_others(home, missing):
    gone = AppException(503, ErrorCode.DOWNSTREAM_UNAVAILABLE, "away")
    home.torrent.pick_torrent.side_effect = [gone, copy()]
    await look(home, episodes=missing)
    state = state_of(home)
    assert (state.done, state.is_running, len(state.found)) == (2, False, 1)
    assert " 1 could not be looked for." in state.details


async def test_nothing_found_and_too_old(home, missing):
    home.torrent.pick_torrent.side_effect = None
    home.torrent.pick_torrent.return_value = None
    await look(home, episodes=missing)
    with pytest.raises(AppException, match="Nothing was found"):
        await home.options_search.accept(EMERGENCY, TITLE, search_id(home))
    home.options_search._search.ended_at -= FOUND_FOR + timedelta(seconds=1)
    assert state_of(home) is None
    with pytest.raises(AppException, match="too old"):
        await home.options_search.accept(EMERGENCY, TITLE, search_id(home))


async def test_one_at_a_time_and_it_can_be_ended(home, missing):
    never = asyncio.Event()

    async def wait(*_, **__):
        await never.wait()

    home.torrent.pick_torrent.side_effect = wait
    request = OptionsSearchRequest(episodes=missing, options=LOWER)
    await home.options_search.start(EMERGENCY, TITLE, request)
    await asyncio.sleep(0)
    assert state_of(home).is_running
    with pytest.raises(AppException, match="still going on"):
        await home.options_search.start(EMERGENCY, TITLE, request)
    with pytest.raises(AppException, match="still going on"):
        await home.options_search.accept(EMERGENCY, TITLE, search_id(home))
    task = home.options_search._search.task
    await home.options_search.forget(TITLE)
    assert task.done() and state_of(home) is None


async def test_what_is_settled_is_not_looked_for(home, missing):
    job = show_job(home, episode=1)
    home.store.update_job(job.id, status=JobStatus.DONE)
    request = OptionsSearchRequest(
        item_ids=[f"job-{job.id}"], episodes=[EpisodeKey(season=9, episode=9)], options=LOWER
    )
    with pytest.raises(AppException, match="taken care of"):
        await home.options_search.start(EMERGENCY, TITLE, request)


def test_only_for_an_admin(call, home, missing):
    body = {"episodes": [{"season": 1, "episode": 1}], "options": ["lower_quality"]}
    for method, path in (("POST", PATH), ("DELETE", PATH), ("POST", f"{PATH}/accept")):
        assert call(ALEX, method, path, json=body).status_code == 403
    assert state_of(home, Asker(id=ALEX, role=Role.GENERAL)) is None
    assert call(SAM, "POST", PATH, json=body).status_code == 202
    assert call(SAM, "GET", f"/titles/show/{SHOW}/status").json()["search"]["total"] == 1
    listed = {who: call(who, "GET", "/attention").json() for who in (SAM, ALEX)}
    assert listed[SAM]["can_search"] and listed[SAM]["search"]["tmdb_id"] == SHOW
    assert not listed[ALEX]["can_search"] and listed[ALEX]["search"] is None
    assert call(SAM, "POST", PATH, json={"options": ["lower_quality"]}).status_code == 422
    assert call(SAM, "DELETE", PATH).status_code == 200


async def test_a_search_that_did_not_work_says_so(home, missing):
    home.torrent.tmdb_detail.side_effect = AppException(502, ErrorCode.DOWNSTREAM_UNAVAILABLE, "x")
    await look(home, episodes=missing)
    assert state_of(home).details == "2 could not be looked for. Try again later."


async def test_one_that_arrived_meanwhile_is_not_fetched_again(home, missing):
    await look(home, episodes=missing)
    other = show_job(home, season=1, episode=1)
    home.store.update_job(other.id, status=JobStatus.DONE)
    assert "1 of 2. 1: Already on its way or in the library." in await get(home)
    assert home.torrent.download.await_count == 1


async def test_only_what_was_seen_is_accepted(home, missing):
    await look(home, episodes=missing)
    seen = search_id(home)
    await look(home, episodes=missing)
    with pytest.raises(AppException, match="another search since"):
        await home.options_search.accept(EMERGENCY, TITLE, seen)
    home.torrent.download.assert_not_awaited()


def wish_for(home, season: int, episode: int | None) -> None:
    wish = Wish(SHOW, season, episode, "Severance", 2022, ALEX, True, datetime.now(UTC))
    home.quick_adds.wishes.ask([wish])
    home.quick_adds.wishes.missed(wish, MissReason.FEW_SHARERS)


@pytest.mark.parametrize(("listed", "episode"), [(4, 4), (0, None), (0, 0)])
async def test_what_was_added_by_itself(home, listed, episode):
    wish_for(home, 1, episode)
    await look(home, episodes=[EpisodeKey(season=1, episode=listed)])
    asked = home.torrent.pick_torrent.await_args.kwargs
    assert (asked["season"], asked["episode"]) == (1, episode)
    assert await get(home) == "Another copy is on its way: 1 of 1."
    [job] = home.store.list_jobs_for_title(*TITLE)
    assert (job.season, job.episode, job.added_by) == (1, episode, ALEX)
    assert home.quick_adds.wishes.all() == []


async def test_what_was_undone_meanwhile_is_not_fetched(home):
    wish_for(home, 1, 4)
    await look(home, episodes=[EpisodeKey(season=1, episode=4)])
    home.quick_adds.wishes.drop(home.quick_adds.wishes.all()[0])
    assert "0 of 1" in await get(home)
    home.torrent.download.assert_not_awaited()


async def test_two_of_the_same_get_different_copies(home):
    jobs = [show_job(home, episode=1, torrent_hash=h * 40) for h in "12"]
    await look(home, jobs=jobs)
    first = state_of(home).found[0].release_name
    assert first in home.torrent.pick_torrent.await_args.kwargs["exclude"]


async def test_an_unreachable_site_costs_one_and_not_all(home):
    jobs = [show_job(home, episode=n, torrent_hash=f"{n}" * 40) for n in (1, 2, 3)]
    await look(home, jobs=jobs)
    home.torrent.download.side_effect = AppException(502, ErrorCode.SOURCE_UNREACHABLE, "x")
    assert "1: The site with the new copy did not answer. The other 2" in await get(home)


async def test_an_undo_while_the_page_is_read_counts(home, monkeypatch):
    wish_for(home, 1, 4)
    await look(home, episodes=[EpisodeKey(season=1, episode=4)])

    async def undone(*_):
        home.quick_adds.wishes.drop(home.quick_adds.wishes.all()[0])
        return True

    monkeypatch.setattr(home.options_search, "_is_missing", undone)
    assert "0 of 1" in await get(home)
    home.torrent.download.assert_not_awaited()


async def test_a_download_that_starts_while_the_page_is_read_counts(home, monkeypatch):
    wish_for(home, 1, 4)
    await look(home, episodes=[EpisodeKey(season=1, episode=4)])

    async def started(*_):
        job = show_job(home, season=1, episode=4)
        home.store.update_job(job.id, status=JobStatus.DOWNLOADING)
        return True

    monkeypatch.setattr(home.options_search, "_is_missing", started)
    assert "0 of 1. 1: Already on its way" in await get(home)
    assert len(home.quick_adds.wishes.all()) == 1


async def test_it_goes_to_whoever_asked_for_the_episode(home):
    follow_show(home, SAM)
    wish_for(home, 2, 4)
    await look(home, episodes=[EpisodeKey(season=2, episode=4)])
    await get(home)
    [job] = home.store.list_jobs_for_title(*TITLE)
    assert job.added_by == ALEX

"""One answer for several episodes that are stuck for the same reason."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from household_helpers import ALEX, KIM, SAM, SHOW, stuck_job
from medialab_contracts import AttentionAction, MediaType, Role
from test_attention import show_job

from medialab_orchestrator.clients.pace import is_background
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.services import group_answers
from medialab_orchestrator.services.household import EMERGENCY, Asker
from medialab_orchestrator.store import JobStatus

TITLE = (MediaType.SHOW, SHOW)


@pytest.fixture(autouse=True)
def found(home, finds):
    finds(5)
    home.jellyfin.scan.return_value = None
    return home


def episodes(home, *numbers, owner=ALEX):
    return [show_job(home, owner, episode=n, torrent_hash=f"{n:x}" * 40) for n in numbers]


def ids(jobs) -> list[str]:
    return [f"job-{job.id}" for job in jobs]


def post(call, jobs, action, who=SAM, *, tmdb_id=SHOW):
    path = f"/titles/show/{tmdb_id}/attention/{action}"
    return call(who, "POST", path, json={"item_ids": ids(jobs)})


async def answer(home, jobs, action, asker=EMERGENCY) -> str:
    """Starts it and waits for its end."""
    result = await home.group_answers.start(asker, TITLE, ids(jobs), action)
    await asyncio.gather(*home.group_answers._tasks)
    return result.text


def run_of(home, asker=EMERGENCY):
    return home.group_answers.seen_by(asker).get(TITLE)


def test_a_group_says_what_helps_all_of_it(call, home):
    episodes(home, 1, 2)
    card = call(SAM, "GET", f"/titles/show/{SHOW}/status").json()
    [group] = card["groups"]
    assert group["actions"] == ["try_another", "try_again", "give_up"]
    own = call(ALEX, "GET", f"/titles/show/{SHOW}/status").json()
    assert own["groups"][0]["actions"] == ["try_another", "ask_admin"]


def test_one_episode_is_no_group(call, home):
    episodes(home, 1)
    card = call(SAM, "GET", f"/titles/show/{SHOW}/status").json()
    assert card["groups"][0]["actions"] == []


async def test_giving_up_all_of_them(home):
    jobs = episodes(home, 1, 2, 3)
    left = episodes(home, 4)
    assert await answer(home, jobs, AttentionAction.GIVE_UP) == "Working on 3."
    assert all(home.store.get_job_by_id(j.id).status is JobStatus.DISMISSED for j in jobs)
    assert home.store.get_job_by_id(left[0].id).status is JobStatus.NEEDS_ATTENTION
    run = run_of(home)
    assert (run.is_running, run.done, run.total) == (False, 3, 3)
    assert run.text == "Given up: 3 of 3."


async def test_another_copy_for_each(home):
    jobs = episodes(home, 1, 2)
    home.torrent.download.side_effect = [{"torrent_hash": h * 40} for h in "ef"]
    await answer(home, jobs, AttentionAction.TRY_ANOTHER)
    assert run_of(home).text == "Another copy is on its way: 2 of 2."
    for job in jobs:
        newest = home.store.list_jobs_for_title(MediaType.SHOW, SHOW)
        assert any(j.episode == job.episode and j.id != job.id for j in newest)


async def test_it_says_how_many_did_not_work_and_why(home, mocker):
    jobs = episodes(home, 1, 2, 3)
    real = group_answers.act

    async def act(ctx, asker, item_id, action):
        if item_id == ids(jobs)[0]:
            raise RuntimeError("away")
        if item_id == ids(jobs)[1]:
            raise AppException(409, "INVALID_INPUT", "No other good copy can be found right now.")
        return await real(ctx, asker, item_id, action)

    mocker.patch.object(group_answers, "act", act)
    await answer(home, jobs, AttentionAction.TRY_ANOTHER)
    text = run_of(home).text
    assert text.startswith("Another copy is on its way: 1 of 3.")
    assert "1: Something went wrong." in text
    assert "1: No other good copy can be found right now." in text


async def test_what_is_still_stuck_did_not_work(home, mocker):
    jobs = episodes(home, 1, 2)
    mocker.patch.object(group_answers, "act")
    await answer(home, jobs, AttentionAction.TRY_AGAIN)
    assert run_of(home).text == "Tried again: 0 of 2. 2: Still stuck."
    await answer(home, jobs, AttentionAction.ASK_ADMIN, Asker(id=ALEX, role=Role.GENERAL))
    assert run_of(home).text == "An admin is asked: 2 of 2."


async def test_what_changed_meanwhile_is_left_out(home):
    jobs = episodes(home, 1, 2, 3)
    home.store.update_job(jobs[0].id, status=JobStatus.DONE)
    text = await answer(home, jobs, AttentionAction.GIVE_UP)
    assert text == "Working on 2. 1 changed meanwhile and is left out."
    assert home.store.get_job_by_id(jobs[0].id).status is JobStatus.DONE


async def test_one_at_a_time_for_a_title(home, mocker):
    jobs = episodes(home, 1, 2)
    go_on, seen = asyncio.Event(), []

    async def act(*args):
        seen.append(is_background())
        await go_on.wait()

    mocker.patch.object(group_answers, "act", act)
    await home.group_answers.start(EMERGENCY, TITLE, ids(jobs), AttentionAction.GIVE_UP)
    await asyncio.sleep(0)
    assert (run_of(home).is_running, run_of(home).done) == (True, 0)
    with pytest.raises(AppException, match="still being carried out"):
        await home.group_answers.start(EMERGENCY, TITLE, ids(jobs), AttentionAction.TRY_AGAIN)
    go_on.set()
    await asyncio.gather(*home.group_answers._tasks)
    assert seen == [True, True]
    assert not is_background()


async def test_stopping_medialab_ends_it(home, mocker):
    jobs = episodes(home, 1, 2)
    mocker.patch.object(group_answers, "act", mocker.AsyncMock(side_effect=asyncio.Event().wait))
    await home.group_answers.start(EMERGENCY, TITLE, ids(jobs), AttentionAction.GIVE_UP)
    await asyncio.sleep(0)
    await home.group_answers.stop()
    assert not run_of(home).is_running


async def test_who_hears_about_it_and_for_how_long(home):
    await answer(home, episodes(home, 1, 2), AttentionAction.GIVE_UP)
    assert run_of(home, Asker(id=KIM, role=Role.GENERAL)) is None
    ended = datetime.now(UTC) - group_answers.SHOWN_FOR - timedelta(seconds=1)
    home.group_answers._runs[TITLE].ended_at = ended
    assert run_of(home) is None


def test_only_what_is_theirs_and_offered(call, home):
    jobs = episodes(home, 1, 2)
    assert post(call, jobs, "give_up", ALEX).status_code == 409
    others = episodes(home, 3, 4, owner=SAM)
    assert post(call, others, "try_another", ALEX).status_code == 409
    assert post(call, jobs, "choose_version").status_code == 409
    assert post(call, jobs, "give_up", tmdb_id=SHOW + 1).status_code == 409
    assert post(call, [], "give_up").status_code == 422
    assert all(home.store.get_job_by_id(j.id).status is JobStatus.NEEDS_ATTENTION for j in jobs)


def test_the_answer_comes_at_once(call, home):
    answered = post(call, episodes(home, 1, 2), "give_up")
    assert answered.status_code == 202, answered.text
    assert (answered.status_code, answered.json()["text"]) == (202, "Working on 2.")


def test_a_movie_is_no_part_of_it(call, home):
    movie = stuck_job(home, SAM)
    assert post(call, [movie], "give_up").status_code == 409

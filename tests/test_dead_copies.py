"""A download that nobody shares is replaced, or somebody is asked."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from household_helpers import ALEX, DUNE, SAM, SHOW, found, refused
from medialab_contracts import (
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    MediaType,
    SeasonFollowMode,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import dead_copies
from medialab_orchestrator.services.another_copy import find_other_copy, take_its_place
from medialab_orchestrator.services.attention import (
    NOBODY_SHARES_MESSAGE,
    TORRENT_GONE_MESSAGE,
)
from medialab_orchestrator.services.dead_copies import SEEN_FOR_SECONDS, DeadCopies, is_dead
from medialab_orchestrator.store import JobStatus, Verdict

HASH = "1" * 40
NEW_HASH = "e" * 40
TOO_LONG = 3600
PARTWAY = {"progress": 0.4, "idle_seconds": 6 * 3600}
DEAD = {
    "hash": HASH,
    "state": "metaDL",
    "progress": 0.0,
    "seeders": 0,
    "availability": 0.0,
    "idle_seconds": TOO_LONG,
}


@pytest.fixture(autouse=True)
def dune(home, finds):
    finds(20)
    shares(home)
    return home


@pytest.fixture
def clock(mocker):
    """Time that only goes on when a test says so."""
    now = mocker.patch.object(dead_copies, "monotonic", return_value=0.0)

    def later(seconds: float) -> None:
        now.return_value += seconds

    return later


def shares(home, *, is_connected=True, **changed) -> None:
    data = [DEAD | changed] if changed.get("state") != "gone" else []
    home.torrent.transfers.return_value = {"data": data, "is_connected": is_connected}


def download(home, *, season=2, episode=6, torrent_hash=HASH, picked="Bad.S02E06", owner=ALEX):
    is_movie = season is None and episode is None and picked != "series"
    job = home.store.create_job(
        release_name="Bad.S02E06",
        media_type=MediaType.MOVIE if is_movie else MediaType.SHOW,
        tmdb_id=DUNE if is_movie else SHOW,
        season=season,
        episode=episode,
        torrent_hash=torrent_hash,
        added_by=owner,
        picked_name=picked,
    )
    return home.store.update_job(job.id, status=JobStatus.DOWNLOADING, resolved_title="Severance")


def follow(home, job, *, season=2) -> None:
    home.watchlist.add(MediaType.SHOW, SHOW, WatchlistAddRequest(title="Severance"))
    start = FollowStart(mode=FollowStartMode.BEGINNING)
    home.watchlist.follow(SHOW, FollowRequest(start=start, level=FollowLevel.DOWNLOAD))
    home.watchlist.record_submission(SHOW, season, 1, job.id)


async def watched(home, clock) -> DeadCopies:
    """Checked every five minutes for a bit over an hour."""
    dead = DeadCopies(home)
    for _ in range(int(SEEN_FOR_SECONDS // 300) + 1):
        await dead.check()
        clock(300)
    return dead


def now(home, job):
    return home.store.get_job_by_id(job.id)


def live(home):
    return [job for job in home.store.list_jobs() if job.status is not JobStatus.DELETED]


@pytest.mark.parametrize(
    "alive",
    [
        {"state": "stoppedDL"},
        {"state": "queuedDL"},
        {"state": "error"},
        {"progress": 1.0},
        {"idle_seconds": TOO_LONG - 1},
        {"idle_seconds": None},
        {"seeders": 1},
        {"seeders": None},
        {"availability": 1.0},
        {"availability": None},
    ],
)
def test_any_sign_of_life_is_enough(alive):
    assert is_dead(DEAD)
    assert not is_dead(DEAD | alive)


def test_sharers_that_never_send_anything_do_not_count():
    listed = DEAD | {"seeders": 5}
    assert not is_dead(listed | {"idle_seconds": 2 * TOO_LONG - 1})
    long_listed = listed | {"idle_seconds": 2 * TOO_LONG}
    assert is_dead(long_listed)
    assert not is_dead(long_listed | {"seeders": None})
    assert not is_dead(long_listed | {"availability": 1.0})


def test_zero_hours_turns_it_off(mocker):
    mocker.patch.object(config, "unstarted_copy_hours", 0)
    assert not is_dead(DEAD | {"idle_seconds": 100 * TOO_LONG})
    assert is_dead(DEAD | PARTWAY)
    mocker.patch.object(config, "dead_copy_hours", 0)
    assert not is_dead(DEAD | PARTWAY)


def test_one_that_stopped_partway_has_more_time():
    assert is_dead(DEAD | PARTWAY)
    assert not is_dead(DEAD | PARTWAY | {"idle_seconds": 6 * 3600 - 1})
    assert not is_dead(DEAD | PARTWAY | {"seeders": 1})


@pytest.mark.parametrize(("sharers", "minutes"), [(0, 60), (3, 120)])
async def test_one_that_never_starts_is_replaced_from_when_it_was_added(
    home, clock, sharers, minutes
):
    job = download(home)
    dead = DeadCopies(home)
    for minute in range(0, minutes + 1, 5):
        assert now(home, job).status is JobStatus.DOWNLOADING
        shares(home, seeders=sharers, idle_seconds=minute * 60)
        await dead.check()
        clock(300)
    assert now(home, job).verdict is Verdict.DEAD


async def test_one_answer_without_sharers_does_not_end_their_time(home, clock):
    job = download(home)
    dead = DeadCopies(home)
    for minute in range(0, 115, 5):
        shares(home, seeders=0 if minute == 70 else 3, idle_seconds=minute * 60)
        await dead.check()
        clock(300)
    assert now(home, job).status is JobStatus.DOWNLOADING


async def test_one_that_stops_partway_is_watched_once_its_time_is_up(home, clock):
    job = download(home)
    dead = DeadCopies(home)
    for minute in range(0, 7 * 60, 5):
        shares(home, progress=0.4, idle_seconds=minute * 60)
        await dead.check()
        assert now(home, job).status is JobStatus.DOWNLOADING
        clock(300)
    shares(home, progress=0.4, idle_seconds=7 * 3600)
    await dead.check()
    assert now(home, job).status is JobStatus.NEEDS_ATTENTION


async def test_another_copy_takes_its_place(home, clock):
    job = download(home)
    await watched(home, clock)
    [new] = live(home)
    assert (new.redo_of, new.added_by, new.tries, new.torrent_hash) == (job.id, ALEX, 0, NEW_HASH)
    assert (now(home, job).status, now(home, job).verdict) == (JobStatus.DELETED, Verdict.DEAD)
    asked = home.torrent.pick_torrent.await_args.kwargs
    assert {HASH, "Bad.S02E06"} <= set(asked["exclude"])
    home.torrent.remove_transfer.assert_awaited_once_with(HASH, delete_files=True)


@pytest.mark.parametrize("change", [{"availability": 1.0}, {"is_connected": False}])
async def test_it_has_to_look_dead_for_an_hour_on_end(home, clock, change):
    job = download(home)
    dead = DeadCopies(home)
    for changed in ({}, change, {}):
        shares(home, **changed)
        for _ in range(7):
            await dead.check()
            clock(300)
    assert now(home, job).status is JobStatus.DOWNLOADING
    home.torrent.pick_torrent.assert_not_awaited()


async def test_a_night_asleep_does_not_count(home, clock):
    job = download(home)
    dead = DeadCopies(home)
    await dead.check()
    clock(8 * 3600)
    await dead.check()
    assert now(home, job).status is JobStatus.DOWNLOADING


async def test_the_third_dead_copy_asks(home, clock):
    for number in ("2", "3"):
        old = download(home, torrent_hash=number * 40)
        home.store.update_job(old.id, status=JobStatus.DELETED, verdict=Verdict.DEAD)
    job = download(home)
    await watched(home, clock)
    assert (now(home, job).status, now(home, job).last_error) == (
        JobStatus.NEEDS_ATTENTION,
        NOBODY_SHARES_MESSAGE,
    )
    home.torrent.pick_torrent.assert_not_awaited()


async def test_without_another_copy_somebody_is_asked(home, clock, call):
    job = download(home)
    home.torrent.pick_torrent.return_value = None
    await watched(home, clock)
    [item] = call(SAM, "GET", "/attention").json()["items"]
    assert item["cause"] == "NOBODY_SHARES"
    assert item["text"] == "Alex is waiting for Severance S2 E6. Nobody is sharing it."
    assert item["actions"] == ["try_another", "choose_version", "keep_waiting", "give_up"]
    [own] = call(ALEX, "GET", "/attention").json()["items"]
    assert own["actions"] == ["try_another", "keep_waiting", "ask_admin"]
    assert now(home, job).torrent_hash == HASH
    home.torrent.remove_transfer.assert_not_awaited()


async def test_a_copy_over_the_limit_is_not_taken(home, clock, finds):
    job = download(home)
    finds(500)
    await watched(home, clock)
    assert now(home, job).status is JobStatus.NEEDS_ATTENTION
    home.torrent.download.assert_not_awaited()


@pytest.mark.parametrize("why", ["has data", "chosen by hand", "chosen for a followed show"])
async def test_what_is_not_thrown_away_by_itself(home, clock, why):
    job = download(home, picked="Bad.S02E06" if why == "has data" else None)
    if why == "chosen for a followed show":
        home.store.update_job(job.id, status=JobStatus.DELETED)
        job = home.store.create_job(
            release_name="Hand.Chosen",
            media_type=MediaType.SHOW,
            tmdb_id=SHOW,
            season=2,
            episode=6,
            torrent_hash=HASH,
            redo_of=job.id,
        )
        home.store.update_job(job.id, status=JobStatus.DOWNLOADING)
        follow(home, job)
    if why == "has data":
        shares(home, **PARTWAY, state="stalledDL", availability=0.4)
    await watched(home, clock)
    assert now(home, job).last_error == NOBODY_SHARES_MESSAGE
    home.torrent.pick_torrent.assert_not_awaited()
    home.torrent.remove_transfer.assert_not_awaited()


async def test_a_dead_season_goes_on_by_episode(home, clock, mocker):
    job = download(home, episode=None, picked=None)
    follow(home, job)
    home.torrent.pick_torrent.return_value = None
    wake = mocker.patch.object(home.follow_poller, "wake")
    await watched(home, clock)
    assert (now(home, job).status, now(home, job).verdict) == (JobStatus.DELETED, Verdict.DEAD)
    assert home.watchlist.submissions(SHOW) == {}
    assert home.watchlist.season_states(SHOW)[2].mode is SeasonFollowMode.EPISODES
    wake.assert_called_once_with(SHOW)


async def test_a_dead_series_goes_on_by_season_without_a_search(home, clock, mocker):
    job = download(home, season=None, episode=None, picked="series")
    follow(home, job)
    wake = mocker.patch.object(home.follow_poller, "wake")
    await watched(home, clock)
    assert now(home, job).status is JobStatus.DELETED
    wake.assert_called_once_with(SHOW)
    home.torrent.pick_torrent.assert_not_awaited()


async def test_the_same_torrent_under_another_name_is_passed_over(home, clock):
    old = download(home, torrent_hash="2" * 40)
    home.store.update_job(old.id, status=JobStatus.DELETED, verdict=Verdict.DEAD)
    download(home)
    home.torrent.pick_torrent.side_effect = [
        found(5) | {"fileName": "Same.Again", "fileUrl": "https://example.com/1"},
        found(5) | {"fileName": "Good.One", "fileUrl": "https://example.com/2"},
    ]
    home.torrent.download.side_effect = [{"torrent_hash": "2" * 40}, {"torrent_hash": NEW_HASH}]
    await watched(home, clock)
    [new] = live(home)
    assert (new.release_name, new.torrent_hash) == ("Good.One", NEW_HASH)
    assert "Same.Again" in home.torrent.pick_torrent.await_args.kwargs["exclude"]


async def test_nothing_but_the_same_torrent_asks(home, clock, call):
    old = download(home, torrent_hash="2" * 40)
    home.store.update_job(old.id, status=JobStatus.DELETED, verdict=Verdict.DEAD)
    download(home)
    home.torrent.pick_torrent.side_effect = [found(5) | {"fileUrl": "https://example.com/1"}] + [
        None
    ] * 9
    home.torrent.download.return_value = {"torrent_hash": "2" * 40}
    await watched(home, clock)
    [item] = call(SAM, "GET", "/attention").json()["items"]
    assert item["text"].endswith("Nobody is sharing it.")
    # There is no torrent that could go on.
    assert item["actions"] == ["try_another", "choose_version", "give_up"]


async def test_a_download_that_comes_alive_during_the_search_stays(home, clock):
    job = download(home)

    async def finds_slowly(*args, **kwargs):
        shares(home, idle_seconds=5)
        return found(5)

    home.torrent.pick_torrent.side_effect = finds_slowly
    await watched(home, clock)
    assert now(home, job).status is JobStatus.DOWNLOADING
    home.torrent.remove_transfer.assert_not_awaited()


async def test_the_searches_stop_after_their_time(home, clock):
    download(home)
    other = download(home, episode=7, torrent_hash="2" * 40)
    both = [DEAD, DEAD | {"hash": "2" * 40}]
    home.torrent.transfers.return_value = {"data": both, "is_connected": True}

    async def takes_long(*args, **kwargs):
        clock(dead_copies.SECONDS_PER_CHECK)
        return found(5)

    home.torrent.pick_torrent.side_effect = takes_long
    home.torrent.download.side_effect = [{"torrent_hash": "3" * 40}, {"torrent_hash": "4" * 40}]
    dead = await watched(home, clock)
    assert home.torrent.pick_torrent.await_count == 1
    await dead.check()
    assert home.torrent.pick_torrent.await_count == 2
    assert now(home, other).status is JobStatus.DELETED


@pytest.mark.parametrize(
    ("changed", "status", "error"),
    [
        ({"idle_seconds": 9}, JobStatus.DOWNLOADING, None),
        ({"idle_seconds": 2 * 3600}, JobStatus.NEEDS_ATTENTION, NOBODY_SHARES_MESSAGE),
        ({"progress": 1.0, "state": "stalledUP"}, JobStatus.DOWNLOADING, None),
        ({"state": "gone"}, JobStatus.NEEDS_ATTENTION, TORRENT_GONE_MESSAGE),
        ({"idle_seconds": None}, JobStatus.NEEDS_ATTENTION, NOBODY_SHARES_MESSAGE),
        ({}, JobStatus.NEEDS_ATTENTION, NOBODY_SHARES_MESSAGE),
    ],
)
async def test_one_that_was_asked_about_goes_on_when_data_comes(home, changed, status, error):
    job = flagged(home)
    shares(home, **changed)
    await DeadCopies(home).check()
    after = now(home, job)
    assert (after.status, after.last_error) == (status, error)
    assert (after.verdict is None) == (status is JobStatus.DOWNLOADING)


def flagged(home):
    return home.store.update_job(
        download(home).id,
        status=JobStatus.NEEDS_ATTENTION,
        last_error=NOBODY_SHARES_MESSAGE,
        verdict=Verdict.DEAD,
    )


async def test_keep_waiting_asks_again_after_a_week(home, clock, call):
    job = flagged(home)
    answer = call(ALEX, "POST", f"/attention/job-{job.id}/keep_waiting").json()["text"]
    assert answer == (
        "The download of Severance S2 E6 goes on. If nobody shares it within 7 days,"
        " it is back here."
    )
    await watched(home, clock)
    assert (now(home, job).status, now(home, job).verdict) == (JobStatus.DOWNLOADING, None)
    over = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    home.store.update_job(job.id, wait_until=over)
    await watched(home, clock)
    assert now(home, job).last_error == NOBODY_SHARES_MESSAGE
    home.torrent.pick_torrent.assert_not_awaited()


def test_giving_up_stops_the_download(home, call):
    job = flagged(home)
    assert call(SAM, "POST", f"/attention/job-{job.id}/give_up").is_success
    assert now(home, job).status is JobStatus.DISMISSED
    home.torrent.remove_transfer.assert_awaited_once_with(HASH, delete_files=True)


def test_giving_up_can_be_tried_again_when_the_torrent_stays(home, call):
    job = flagged(home)
    home.torrent.remove_transfer.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    assert not call(SAM, "POST", f"/attention/job-{job.id}/give_up").is_success
    assert now(home, job).status is JobStatus.NEEDS_ATTENTION


@pytest.mark.parametrize("path", ["/jobs/{id}/dismiss", "/jobs/dismiss"])
def test_dismissing_stops_the_download_too(home, call, path):
    job = flagged(home)
    body = {"job_ids": [job.id]} if path == "/jobs/dismiss" else None
    assert call(SAM, "POST", path.format(id=job.id), json=body).is_success
    assert now(home, job).status is JobStatus.DISMISSED
    home.torrent.remove_transfer.assert_awaited_once_with(HASH, delete_files=True)


async def test_a_dead_movie_is_replaced(home, clock):
    job = download(home, season=None, episode=None, picked="Bad.Movie")
    await watched(home, clock)
    [new] = live(home)
    assert (new.redo_of, new.media_type) == (job.id, MediaType.MOVIE)


async def test_a_search_that_keeps_breaking_off_asks_in_the_end(home, clock):
    job = download(home)
    home.torrent.pick_torrent.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    dead = await watched(home, clock)
    assert now(home, job).status is JobStatus.DOWNLOADING
    for _ in range(dead_copies.FAILURES_MAX):
        await dead.check()
    assert now(home, job).last_error == NOBODY_SHARES_MESSAGE
    assert home.torrent.pick_torrent.await_count == dead_copies.FAILURES_MAX


async def test_what_an_admin_allowed_has_no_limit(home, clock, finds, mocker):
    download(home)
    finds(500)
    mocker.patch.object(home.watchlist, "is_rest_allowed", return_value=True)
    await watched(home, clock)
    assert [j.torrent_hash for j in live(home)] == [NEW_HASH]


async def test_only_one_of_two_gets_to_replace_it(home):
    job = flagged(home)
    copy = await find_other_copy(home, job, title="Severance", owner_id=None)
    home.store.files_lock = asyncio.Lock()
    await home.store.files_lock.acquire()
    both = [asyncio.create_task(take_its_place(home, job, copy)) for _ in range(2)]
    await asyncio.sleep(0)
    home.store.files_lock.release()
    results = await asyncio.gather(*both, return_exceptions=True)
    assert [isinstance(r, AppException) for r in results] == [False, True]
    home.torrent.download.assert_awaited_once()


async def test_a_dismissed_dead_release_is_not_taken_again(home, clock):
    old = download(home, torrent_hash="2" * 40)
    home.store.update_job(old.id, status=JobStatus.DISMISSED, verdict=Verdict.DEAD)
    download(home)
    home.torrent.download.return_value = {"torrent_hash": "2" * 40}
    home.torrent.pick_torrent.side_effect = [found(5) | {"fileUrl": "https://example.com/1"}] + [
        None
    ] * 9
    await watched(home, clock)
    assert [j.last_error for j in live(home) if j.status is JobStatus.NEEDS_ATTENTION] == [
        NOBODY_SHARES_MESSAGE
    ]


async def test_nothing_happens_while_a_person_deals_with_it(home, clock):
    job = download(home)
    home.attention.being_handled.add(f"job-{job.id}")
    await watched(home, clock)
    assert now(home, job).status is JobStatus.DOWNLOADING


async def test_one_that_finished_after_all_is_not_dead(home):
    job = flagged(home)
    await home.worker.process(HASH)
    assert now(home, job).verdict is None

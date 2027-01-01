"""One list of what needs somebody, dealt with once, and told to the admins."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from household_helpers import (
    ALEX,
    BEST,
    DISCORD,
    DUNE,
    KIM,
    SAM,
    SHOW,
    Usage,
    account,
    refused,
    stuck_job,
)
from medialab_contracts import (
    AttentionAction,
    AttentionItem,
    AttentionKind,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    LibraryFilesResponse,
    LibraryTitle,
    LibraryTitlesResponse,
    MediaType,
    MovieFollowRequest,
    NoticeDetail,
    PersonUpdate,
    ReleaseQuality,
    Role,
    WatchlistAddRequest,
)

from medialab_orchestrator.clients.pace import is_background, waits_when_refused
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import attention_desk
from medialab_orchestrator.services import limits as limits_module
from medialab_orchestrator.services.attention import (
    TORRENT_GONE_MESSAGE,
    download_error_message,
    not_submitted_message,
)
from medialab_orchestrator.services.attention_desk import (
    TOLD_AFTER,
    act,
    drop_what_is_gone,
    tell_admins,
)
from medialab_orchestrator.services.attention_items import scoped_title
from medialab_orchestrator.services.household import EMERGENCY
from medialab_orchestrator.services.movies import note_submitted
from medialab_orchestrator.services.storage import BYTES_PER_GB
from medialab_orchestrator.store import JobStatus

ITEM = "d" * 32
ALEX_DISCORD = "223456789012345678"
STALLED = download_error_message("error", 3)


@pytest.fixture(autouse=True)
def dune(home, finds):
    """TMDB knows Dune, and a 20 GB copy of it is found."""
    finds(20)
    home.jellyfin.scan.return_value = None
    return home


def ours(call, who=SAM) -> list[dict]:
    return call(who, "GET", "/attention").json()["items"]


def press(call, item_id: str, action: str, who=SAM):
    return call(who, "POST", f"/attention/{item_id}/{action}")


def show_job(
    home, owner=ALEX, *, error=STALLED, season=2, episode=6, torrent_hash="1" * 40, size=5
):
    job = home.store.create_job(
        release_name="Severance.S02E06.1080p.BAD",
        media_type=MediaType.SHOW,
        tmdb_id=SHOW,
        season=season,
        episode=episode,
        torrent_hash=torrent_hash,
        added_by=owner,
        size_bytes=size * BYTES_PER_GB,
    )
    return home.store.update_job(
        job.id, status=JobStatus.NEEDS_ATTENTION, last_error=error, resolved_title="Severance"
    )


def follow_show(home, owner=ALEX) -> None:
    home.watchlist.add(MediaType.SHOW, SHOW, WatchlistAddRequest(title="Silo"), added_by=owner)
    start = FollowStart(mode=FollowStartMode.BEGINNING)
    home.watchlist.follow(SHOW, FollowRequest(start=start, level=FollowLevel.DOWNLOAD))


def in_library(home) -> None:
    title = LibraryTitle(
        item_id=ITEM,
        media_type=MediaType.MOVIE,
        title="Arrival",
        path="/x",
        size_bytes=14 * BYTES_PER_GB,
    )
    home.jellyfin.library_title_files.return_value = LibraryFilesResponse(title=title, files=[])
    home.jellyfin.library_titles.return_value = LibraryTitlesResponse(titles=[title])


# What it says, and to whom


def test_a_stuck_download(call, home):
    job = show_job(home)
    [item] = ours(call)
    assert item["id"] == f"job-{job.id}"
    assert item["text"] == "Alex is waiting for Severance S2 E6. The copy stopped downloading."
    assert item["actions"] == ["try_another", "try_again", "choose_version", "give_up"]
    [own] = ours(call, ALEX)
    assert own["text"] == "Severance S2 E6 is stuck. The copy stopped downloading."
    assert (own["actions"], own["admin"]) == (["try_another", "ask_admin"], "Sam")
    assert call(ALEX, "GET", "/coming-up").json()["attention"] == [own]


def test_a_stuck_title_of_their_own_is_no_card_as_well(call, home):
    show_job(home)
    assert call(ALEX, "GET", "/coming-up").json()["waiting"] == []


@pytest.mark.parametrize(
    ("error", "placed", "actions"),
    [
        (TORRENT_GONE_MESSAGE, [], ["try_another", "choose_version", "give_up"]),
        ("RENAME: no", [], ["try_again", "try_another", "choose_version", "give_up"]),
        ("SCAN: no", ["/x/a.mkv"], ["try_again", "give_up"]),
    ],
)
def test_only_what_can_help_is_offered(call, home, error, placed, actions):
    job = show_job(home, error=error)
    home.store.update_job(job.id, placed_paths=placed)
    assert ours(call)[0]["actions"] == actions


def test_what_is_in_the_library_already_goes_to_the_admin(call, home):
    job = show_job(home, error="SCAN: no")
    home.store.update_job(job.id, placed_paths=["/x/a.mkv"])
    [own] = ours(call, ALEX)
    assert own["actions"] == []
    assert own["text"].endswith("Sam is on it.")


def test_others_problems_are_not_theirs(call, home):
    job = show_job(home, SAM)
    assert ours(call, ALEX) == []
    assert press(call, f"job-{job.id}", "try_another", ALEX).status_code == 409
    home.torrent.pick_torrent.assert_not_awaited()


def test_a_general_user_can_only_do_what_is_offered(call, home):
    in_library(home)
    call(ALEX, "POST", f"/library/{ITEM}/done-with")
    home.household.people.arrived(account(KIM, "Kim"))
    job = show_job(home)
    follow_show(home)
    ids = [f"job-{job.id}", f"person-{KIM}", f"done-{ITEM}"]
    for item_id in ids:
        for action in AttentionAction:
            if item_id == ids[0] and action.value in ("try_another", "ask_admin"):
                continue
            assert press(call, item_id, action.value, ALEX).status_code == 409, (item_id, action)
    assert home.store.get_job_by_id(job.id).status is JobStatus.NEEDS_ATTENTION
    assert [p.name for p in home.household.waiting()] == ["Kim"]
    assert len(home.done_with.all()) == 1


# Another copy


def test_another_copy_leaves_out_what_failed(call, home):
    job = show_job(home)
    home.torrent.download.return_value = {"torrent_hash": "e" * 40}
    answer = press(call, f"job-{job.id}", "try_another", ALEX)
    assert answer.json()["text"] == "Another copy of Severance S2 E6 is on its way."
    asked = home.torrent.pick_torrent.await_args.kwargs
    assert set(asked["exclude"]) == {"1" * 40, "Severance.S02E06.1080p.BAD"}
    assert (asked["season"], asked["episode"]) == (2, 6)
    assert home.store.get_job_by_id(job.id).status is JobStatus.DELETED
    [new] = [j for j in home.store.list_jobs() if j.status is not JobStatus.DELETED]
    assert (new.redo_of, new.added_by, new.tries) == (job.id, ALEX, 1)
    assert (new.season, new.episode, new.size_bytes) == (2, 6, 20 * BYTES_PER_GB)
    assert ours(call) == []
    assert press(call, f"job-{job.id}", "try_another", ALEX).json()["detail"] == (
        "Already taken care of."
    )


def test_earlier_failures_stay_left_out_and_two_tries_are_enough(call, home):
    current = show_job(home)
    for number in ("2", "3"):
        home.torrent.download.return_value = {"torrent_hash": number * 40}
        assert press(call, f"job-{current.id}", "try_another", ALEX).is_success
        [current] = [j for j in home.store.list_jobs() if j.status is not JobStatus.DELETED]
        home.store.update_job(current.id, status=JobStatus.NEEDS_ATTENTION, last_error=STALLED)
    assert {"1" * 40, "2" * 40} <= set(home.torrent.pick_torrent.await_args.kwargs["exclude"])
    [own] = ours(call, ALEX)
    assert (own["actions"], own["text"].endswith("Sam is on it.")) == ([], True)
    home.torrent.download.return_value = {"torrent_hash": "4" * 40}
    assert press(call, f"job-{current.id}", "try_another").is_success
    [last] = [j for j in home.store.list_jobs() if j.status is not JobStatus.DELETED]
    assert last.tries == 2  # an admin's try is not one of theirs


def test_what_was_called_off_may_be_picked(call, home):
    called_off = show_job(home, torrent_hash="9" * 40)
    home.store.update_job(called_off.id, status=JobStatus.DELETED)
    job = show_job(home)
    press(call, f"job-{job.id}", "try_another")
    assert "9" * 40 not in home.torrent.pick_torrent.await_args.kwargs["exclude"]


def test_no_other_copy_goes_to_the_admin(call, home):
    job = show_job(home)
    home.torrent.pick_torrent.return_value = None
    answer = press(call, f"job-{job.id}", "try_another", ALEX).json()["text"]
    assert answer == "No other good copy can be found right now. Sam is on it."
    assert ours(call, ALEX)[0]["actions"] == []
    assert press(call, f"job-{job.id}", "try_another").status_code == 409
    assert home.store.get_job_by_id(job.id).status is JobStatus.NEEDS_ATTENTION


def test_another_copy_stays_within_the_limits(call, home, finds):
    job = show_job(home)
    finds(120)
    answer = press(call, f"job-{job.id}", "try_another", ALEX).json()["text"]
    assert answer.startswith("The only other copy is larger than you may add.")
    home.torrent.download.assert_not_awaited()
    assert press(call, f"job-{job.id}", "try_another").is_success


def test_a_download_that_is_gone_frees_no_space(call, home, finds, mocker):
    """Nothing of it was still to come, so the new one needs all of its size."""
    mocker.patch.object(
        limits_module.shutil, "disk_usage", return_value=Usage(0, 0, 60 * BYTES_PER_GB)
    )
    job = show_job(home, error=TORRENT_GONE_MESSAGE, size=50)
    finds(50)
    answer = press(call, f"job-{job.id}", "try_another", ALEX).json()["text"]
    assert answer.startswith("The only other copy is larger than you may add.")
    home.torrent.download.assert_not_awaited()


def test_another_recording_for_a_recording(call, home):
    job = stuck_job(home, ALEX)
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    note_submitted(home.watchlist, job, is_capture=True)
    press(call, f"job-{job.id}", "try_another")
    assert home.torrent.pick_torrent.await_args.kwargs["quality"] is ReleaseQuality.CAPTURE


def test_a_recording_stays_one_after_a_try(call, home):
    job = stuck_job(home, ALEX)
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    note_submitted(home.watchlist, job, is_capture=True)
    home.torrent.download.return_value = {"torrent_hash": "2" * 40}
    assert press(call, f"job-{job.id}", "try_another").is_success
    jobs = home.watchlist.movie_jobs(DUNE)
    assert jobs.job_id == jobs.cam_job_id != job.id


@pytest.mark.parametrize("when", ["search", "files"])
@pytest.mark.parametrize("now", [JobStatus.DONE, JobStatus.DOWNLOADING])
async def test_a_download_that_recovers_meanwhile_is_left_alone(home, mocker, when, now):
    job = show_job(home)
    follow_show(home)
    best = home.torrent.pick_torrent.return_value

    def recovers():
        placed = ["/x/a.mkv"] if now is JobStatus.DONE else []
        home.store.update_job(job.id, status=now, last_error=None, placed_paths=placed)

    async def pick(*_, **__):
        if when == "search":
            recovers()
        else:
            asyncio.get_running_loop().call_soon(recovers)
        return best

    home.torrent.pick_torrent.side_effect = pick
    if when == "files":
        await home.store.files_lock.acquire()
        asyncio.get_running_loop().call_later(0.05, home.store.files_lock.release)
    with pytest.raises(AppException) as refusal:
        await act(home, EMERGENCY, f"job-{job.id}", AttentionAction.TRY_ANOTHER)
    assert refusal.value.status_code == 409
    [left] = home.store.list_jobs()
    assert (left.id, left.status) == (job.id, now)
    home.torrent.download.assert_not_awaited()


def test_a_copy_that_never_started_can_still_be_good(call, home):
    """Without the VPN nothing starts, however often it is tried."""
    job = show_job(home, torrent_hash=None, error=not_submitted_message("no VPN"))
    best = home.torrent.pick_torrent.return_value

    async def only_one(*_, exclude, **__):
        return None if "Severance.S02E06.1080p.BAD" in exclude else best

    home.torrent.pick_torrent.side_effect = only_one
    home.torrent.download.side_effect = AppException(502, ErrorCode.DOWNSTREAM_UNAVAILABLE, "no")
    assert press(call, f"job-{job.id}", "try_another", ALEX).status_code == 502
    [again] = [j for j in home.store.list_jobs() if j.status is not JobStatus.DELETED]
    assert again.tries == 0
    assert "try_another" in ours(call, ALEX)[0]["actions"]


def test_a_movie_without_a_date(call, home, mocker):
    mocker.patch(
        "medialab_orchestrator.services.another_copy.resolve_title_year", return_value=("Dune", 0)
    )
    press(call, f"job-{stuck_job(home, ALEX).id}", "try_another")
    assert home.torrent.pick_torrent.await_args.kwargs["year"] is None


def test_a_whole_show_can_be_chosen_by_hand(call, home):
    show_job(home, season=None, episode=None, error=TORRENT_GONE_MESSAGE)
    assert ours(call)[0]["actions"] == ["choose_version", "give_up"]


def test_a_stuck_whole_series_goes_on_by_season(call, home, mocker):
    job = show_job(home, season=None, episode=None, error=TORRENT_GONE_MESSAGE)
    follow_show(home)
    for season in (1, 2):
        home.watchlist.record_submission(SHOW, season, 1, job.id)
    wake = mocker.patch.object(home.follow_poller, "wake")
    assert ours(call)[0]["actions"] == ["try_another", "choose_version", "give_up"]
    answer = press(call, f"job-{job.id}", "try_another").json()["text"]
    assert answer == "Silo is looked for season by season."
    assert home.watchlist.submissions(SHOW) == {}
    assert home.store.get_job_by_id(job.id).status is JobStatus.DELETED
    home.torrent.remove_transfer.assert_awaited_once_with(job.torrent_hash, delete_files=True)
    wake.assert_called_once_with(SHOW)
    home.torrent.pick_torrent.assert_not_awaited()


async def test_two_presses_at_once_do_it_once(home):
    job = show_job(home)
    started, go_on = asyncio.Event(), asyncio.Event()
    found = home.torrent.pick_torrent.return_value

    async def slow(*_, **__):
        started.set()
        await go_on.wait()
        return found

    home.torrent.pick_torrent.side_effect = slow
    first = asyncio.create_task(act(home, EMERGENCY, f"job-{job.id}", AttentionAction.TRY_ANOTHER))
    await started.wait()
    with pytest.raises(AppException) as refusal:
        await act(home, EMERGENCY, f"job-{job.id}", AttentionAction.GIVE_UP)
    assert refusal.value.detail == "Already taken care of."
    go_on.set()
    await first
    assert home.torrent.download.await_count == 1


# The other buttons of a stuck download


def test_ask_sam(call, home):
    job = show_job(home)
    assert press(call, f"job-{job.id}", "ask_admin", ALEX).json()["text"] == "Sam is on it."
    assert ours(call, ALEX)[0]["actions"] == []
    home.household.people.set_role(ALEX, Role.ADMIN)
    home.household.people.arrived(account(KIM, "Kim"))
    home.household.people.approve(KIM, Role.GENERAL)
    show_job(home, KIM, torrent_hash="2" * 40)
    home.coming_up.forget()
    [_, item] = ours(call)
    assert item["admin"] is None  # there are two


@pytest.mark.parametrize(("progress", "status"), [(0.4, "DOWNLOADING"), (None, "NEEDS_ATTENTION")])
def test_trying_again_never_places_half_a_file(call, home, progress, status):
    job = show_job(home)
    transfers = [{"hash": "1" * 40, "progress": progress, "state": "error"}]
    home.torrent.transfers.return_value = {"data": transfers if progress else []}
    answer = press(call, f"job-{job.id}", "try_again")
    assert answer.is_success is (progress is not None)
    after = home.store.get_job_by_id(job.id)
    assert after.status.value == status
    home.torrent.remove_transfer.assert_not_awaited()
    if not progress:
        assert call(SAM, "POST", f"/jobs/{job.id}/retry").status_code == 409
        assert home.store.get_job_by_id(job.id).last_error == TORRENT_GONE_MESSAGE
    if progress:
        home.torrent.resume_transfer.assert_awaited_once_with("1" * 40)
    else:
        assert after.last_error == TORRENT_GONE_MESSAGE


def test_trying_again_says_when_it_did_not_help(call, home, mocker):
    job = show_job(home, error="RENAME: no")

    async def fails(_):
        return home.store.update_job(job.id, status=JobStatus.FAILED)

    mocker.patch.object(home.worker, "process", side_effect=fails)
    answer = press(call, f"job-{job.id}", "try_again").json()["text"]
    assert answer == "Severance S2 E6 did not work yet. It is tried a few more times."


def test_giving_up_a_movie_takes_it_off_the_list(call, home):
    job = stuck_job(home, ALEX)
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    note_submitted(home.watchlist, job)
    assert press(call, f"job-{job.id}", "give_up").json()["text"] == "Dune is not added."
    assert home.store.get_job_by_id(job.id).status is JobStatus.DISMISSED
    assert home.watchlist.get(MediaType.MOVIE, DUNE) is None
    assert ours(call) == []


def test_giving_up_one_download_leaves_another_one_going(call, home):
    stuck, going = stuck_job(home, ALEX), stuck_job(home, ALEX, "2" * 40)
    home.store.update_job(going.id, status=JobStatus.DOWNLOADING)
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    note_submitted(home.watchlist, going)
    press(call, f"job-{stuck.id}", "give_up")
    assert home.watchlist.get(MediaType.MOVIE, DUNE) is not None


def test_a_movie_that_stopped(call, home):
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    job = stuck_job(home, ALEX)
    note_submitted(home.watchlist, job)
    home.store.update_job(job.id, status=JobStatus.DISMISSED)
    [item] = ours(call)
    assert item["text"] == "Alex is waiting for Dune. The download stopped."
    assert press(call, item["id"], "try_again").json()["text"] == "Looking for Dune again."
    assert ours(call) == []


# The other items


def test_over_the_limit(call, home, finds):
    finds(120)
    call(ALEX, "POST", "/download/best", json=BEST)
    [item] = ours(call)
    assert item["text"] == (
        "Alex wants Dune, 120 GB. That is more than they may add without asking."
    )
    assert item["actions"] == ["allow", "decline"]
    assert press(call, item["id"], "add_rest").json()["text"] == "Dune is being added."
    assert press(call, item["id"], "allow").status_code == 409
    assert home.torrent.download.await_count == 1


def test_done_with_a_title(call, home):
    in_library(home)
    answer = call(ALEX, "POST", f"/library/{ITEM}/done-with").json()["text"]
    assert answer == "Thank you. Sam decides whether Arrival goes."
    call(ALEX, "POST", f"/library/{ITEM}/done-with")
    [item] = ours(call)
    assert item["text"] == "Alex is done with Arrival, 14 GB."
    assert (item["actions"], item["item_id"]) == (["delete", "keep"], ITEM)
    assert press(call, item["id"], "delete").json()["detail"] == "This needs a choice first."
    assert press(call, item["id"], "keep").json()["text"] == "Arrival stays in the library."
    assert ours(call) == []


async def test_a_title_that_left_the_library_is_not_asked_about(call, home):
    in_library(home)
    call(ALEX, "POST", f"/library/{ITEM}/done-with")
    await drop_what_is_gone(home)
    assert len(home.done_with.all()) == 1
    home.jellyfin.library_titles.return_value = LibraryTitlesResponse(titles=[])
    await drop_what_is_gone(home)
    assert len(home.done_with.all()) == 1  # nothing at all means it could not be read
    other = LibraryTitle(item_id="f" * 32, media_type=MediaType.MOVIE, title="Heat", path="/y")
    home.jellyfin.library_titles.return_value = LibraryTitlesResponse(titles=[other])
    await drop_what_is_gone(home)
    assert home.done_with.all() == []


@pytest.mark.parametrize(
    ("action", "role"), [("approve", Role.GENERAL), ("approve_admin", Role.ADMIN)]
)
def test_a_new_person(call, home, action, role):
    home.household.people.arrived(account(KIM, "Kim"))
    [item] = ours(call)
    assert item["text"] == '"Kim" wants to use medialab.'
    assert press(call, item["id"], action).is_success
    assert home.household.people.get(KIM).role is role
    assert press(call, item["id"], "refuse").status_code == 409
    assert home.household.people.get(KIM)


def test_nobody_is_let_in_from_discord(call, home):
    connect(home, SAM, DISCORD)
    home.household.people.arrived(account(KIM, "Kim"))
    [item] = ours(call, f"discord:{DISCORD}")
    assert item["actions"] == []
    assert "on the website" in item["text"]
    for action in ("approve", "approve_admin", "refuse"):
        assert press(call, item["id"], action, f"discord:{DISCORD}").status_code == 409
    assert [p.name for p in home.household.waiting()] == ["Kim"]


# Messages


def connect(home, person_id: str, discord_user_id: str) -> None:
    home.bot_people.seen(discord_user_id, "user", "User")
    home.bot_people.approve(discord_user_id)
    home.household.update(EMERGENCY, person_id, PersonUpdate(discord_user_id=discord_user_id))


def messages(home, detail=NoticeDetail.FULL) -> list[tuple[str, str]]:
    return [(n.recipient_id, n.content) for n in home.notices.hand_out(detail) if n.show_attention]


@pytest.fixture
def sam_on_discord(home, mocker):
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)
    connect(home, SAM, DISCORD)
    connect(home, ALEX, ALEX_DISCORD)
    return home


async def test_admins_are_told_once_in_one_message(sam_on_discord):
    home = sam_on_discord
    show_job(home, None)
    in_library(home)
    home.household.people.arrived(account(KIM, "Kim"))
    follow_show(home)
    await tell_admins(home)
    await tell_admins(home)
    [(who, text)] = messages(home)
    assert who == DISCORD
    assert text.splitlines() == [
        '"Kim" wants to use medialab.',
        "Silo S2 E6 is stuck.",
    ]


async def test_their_own_download_is_theirs_first(sam_on_discord, call):
    home = sam_on_discord
    job = show_job(home)
    await tell_admins(home)
    assert messages(home) == []
    press(call, f"job-{job.id}", "ask_admin", ALEX)
    await tell_admins(home)
    assert messages(home) == [(DISCORD, "Alex needs you: Severance S2 E6 is stuck.")]


async def test_after_a_day_an_admin_hears_about_it(sam_on_discord):
    home = sam_on_discord
    show_job(home)
    await tell_admins(home)
    long_ago = (datetime.now(UTC) - TOLD_AFTER - timedelta(minutes=1)).isoformat()
    with home.store.transaction() as cur:
        cur.execute("UPDATE attention_item SET first_seen = ?", (long_ago,))
    await tell_admins(home)
    assert len(messages(home)) == 1


async def test_what_comes_back_is_told_again(sam_on_discord):
    home = sam_on_discord
    job = show_job(home, SAM)
    await tell_admins(home)
    home.store.update_job(job.id, status=JobStatus.DOWNLOADING)
    home.coming_up.forget()
    await tell_admins(home)
    home.store.update_job(job.id, status=JobStatus.NEEDS_ATTENTION)
    home.coming_up.forget()
    await tell_admins(home)
    [(_, text)] = messages(home)
    assert text.splitlines() == ["Severance S2 E6 is stuck."] * 2


async def test_it_is_not_told_again_while_somebody_deals_with_it(sam_on_discord):
    home = sam_on_discord
    show_job(home, SAM)
    await tell_admins(home)
    [item_id] = home.attention.marks()
    home.attention.being_handled.add(item_id)
    home.attention.keep([])
    assert home.attention.marks()[item_id].is_told
    home.attention.being_handled.clear()
    home.attention.keep([])
    assert home.attention.marks() == {}


async def test_no_name_or_title_at_discreet(sam_on_discord):
    home = sam_on_discord
    show_job(home, SAM)
    await tell_admins(home)
    assert messages(home, NoticeDetail.DISCREET) == [(DISCORD, "Something needs you.")]


async def test_nothing_is_owed_while_messages_are_off(sam_on_discord, mocker):
    home = sam_on_discord
    show_job(home, SAM)
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.OFF)
    await tell_admins(home)
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)
    await tell_admins(home)
    assert messages(home) == []


async def test_it_waits_until_an_admin_can_be_told(home, mocker):
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)
    show_job(home, SAM)
    await tell_admins(home)
    connect(home, SAM, DISCORD)
    await tell_admins(home)
    assert len(messages(home)) == 1


@pytest.mark.parametrize("change", ["role", "discord", "account"])
async def test_who_is_no_admin_anymore_gets_nothing_that_waited(sam_on_discord, change):
    home = sam_on_discord
    home.household.people.set_role(ALEX, Role.ADMIN)
    show_job(home, None)
    await tell_admins(home)
    if change == "role":
        home.household.people.set_role(SAM, Role.GENERAL)
    elif change == "discord":
        home.household.people.connect_discord(SAM, None)
    else:
        home.household.people.follow_accounts(
            [account(ALEX, "alex"), account(SAM, "sam", is_enabled=False)]
        )
        assert DISCORD not in ready(home, ALEX)
    assert DISCORD not in [recipient for recipient, _ in messages(home)]


async def test_a_name_cannot_hold_a_link(sam_on_discord):
    home = sam_on_discord
    home.household.people.rename(ALEX, "[Sign in](https://x.test)\n**medialab**")
    home.household.people.set_role(ALEX, Role.ADMIN)
    show_job(home, ALEX)
    await tell_admins(home)
    [text] = [text for recipient, text in messages(home) if recipient == DISCORD]
    assert text == (
        r"\[Sign in\](https://x.test) \*\*medialab\*\* needs you: Severance S2 E6 is stuck."
    )


def ready(home, owner) -> dict[str, str]:
    job = home.store.create_job(
        release_name="dune", media_type=MediaType.MOVIE, tmdb_id=DUNE, added_by=owner
    )
    home.store.update_job(job.id, resolved_title="Dune")
    home.notices.finish_job(job.id, NoticeDetail.FULL)
    return {
        n.recipient_id: n.content
        for n in home.notices.hand_out(NoticeDetail.FULL)
        if "Dune" in n.content
    }


@pytest.mark.parametrize(("owners", "name"), [((ALEX, ALEX), ", added by Alex"), ((ALEX, SAM), "")])
def test_a_season_is_one_message_whoever_added_its_episodes(sam_on_discord, owners, name):
    home = sam_on_discord
    for episode, owner in enumerate(owners, 1):
        job = home.store.create_job(
            release_name="silo", media_type=MediaType.SHOW, tmdb_id=125988, season=6,
            episode=episode, added_by=owner,
        )  # fmt: skip
        home.store.update_job(job.id, resolved_title="Silo")
        home.notices.finish_job(job.id, NoticeDetail.FULL)
    told = [
        n.content for n in home.notices.hand_out(NoticeDetail.FULL) if n.recipient_id == DISCORD
    ]
    assert [text for text in told if "Silo" in text] == [
        f"Silo Season 6: 2 episodes are ready to watch{name}. Just added: Episode 2"
    ]


def test_ready_messages_say_who_added_it(sam_on_discord):
    home = sam_on_discord
    home.bot_people.seen("323456789012345678", "guest", "Guest")
    home.bot_people.approve("323456789012345678")
    plain = "Dune is ready to watch"
    guest = {"323456789012345678": plain}
    assert ready(home, ALEX) == {
        DISCORD: f"{plain}, added by Alex",
        ALEX_DISCORD: plain,
        **guest,
    }


@pytest.mark.parametrize(
    ("owner", "text"),
    [
        (SAM, "Dune is ready to watch"),
        (None, "Dune is ready to watch"),
        (f"discord:{DISCORD[::-1]}", "Dune is ready to watch, added by Guest"),
    ],
)
def test_a_general_user_hears_only_about_their_own(sam_on_discord, owner, text):
    home = sam_on_discord
    home.bot_people.seen(DISCORD[::-1], "guest", "Guest")
    assert ready(home, owner) == {DISCORD: text}


async def test_a_refused_download_can_be_asked_about(call, home):
    job = show_job(home)
    home.torrent.download.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    assert not press(call, f"job-{job.id}", "try_another", ALEX).is_success
    [own] = ours(call, ALEX)
    assert own["text"] == "Dune S2 E6 is stuck. The download did not start."
    assert own["actions"] == ["try_another", "ask_admin"]


@pytest.mark.parametrize(
    ("season", "episode", "text"),
    [
        (2, 6, "The Office (UK, 2001) S2 E6"),
        (2, None, "The Office (UK, 2001) season 2"),
        (None, None, "The Office (UK, 2001)"),
    ],
)
def test_a_name_that_is_shared_says_its_country(season, episode, text):
    item = AttentionItem(
        kind=AttentionKind.STUCK_DOWNLOAD,
        title="The Office",
        country="UK",
        year="2001",
        season=season,
        episode=episode,
    )
    assert scoped_title(item) == text


@pytest.mark.parametrize(("action", "waits"), [("try_another", True), ("give_up", False)])
def test_what_searches_waits_for_its_turn(call, home, mocker, action, waits):
    seen = []

    async def handler(*_):
        seen.append(waits_when_refused())
        assert not is_background()
        return "Done."

    mocker.patch.dict(attention_desk._HANDLERS, {AttentionAction(action): handler})
    job = show_job(home, SAM)
    for _ in range(2):
        assert press(call, f"job-{job.id}", action).is_success
    assert seen == [waits] * 2
    assert not waits_when_refused()

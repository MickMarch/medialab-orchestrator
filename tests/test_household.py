"""Signing in, who may do what, whose a title is, and the limits of a general user."""

import asyncio
import re
from collections import namedtuple
from unittest.mock import AsyncMock

import pytest
from medialab_contracts import (
    API_PREFIX,
    PERSON_HEADER,
    AttentionKind,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    JellyfinAccount,
    LimitReason,
    MediaType,
    MovieFollowRequest,
    Role,
    SignInRequest,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.access import ACCESS, Access, access_of
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.main import app
from medialab_orchestrator.services import limits as limits_module
from medialab_orchestrator.services.household import TRIES_PER_NAME, TRIES_WINDOW_SECONDS, Tries
from medialab_orchestrator.services.storage import BYTES_PER_GB
from medialab_orchestrator.store import JobStatus
from medialab_orchestrator.store.household import LastAdminError
from medialab_orchestrator.store.limit_requests import LimitRequest

SAM, ALEX, KIM = "a" * 32, "b" * 32, "c" * 32
DISCORD = "123456789012345678"
DUNE, SHOW = 438631, 95396
KEY = {"X-API-Key": "test-api-key"}
Usage = namedtuple("Usage", "total used free")


def account(person_id: str, name: str, **more) -> JellyfinAccount:
    return JellyfinAccount(**({"id": person_id, "name": name, "is_enabled": True} | more))


@pytest.fixture
def home(context, mocker):
    """Sam is the admin, Alex a general user."""
    mocker.patch.object(
        limits_module.shutil, "disk_usage", return_value=Usage(0, 0, 1000 * BYTES_PER_GB)
    )
    context.torrent.transfers.return_value = {"data": []}
    context.torrent.tmdb_detail.return_value = {
        "data": {"title": "Dune", "name": "Dune", "release_date": "2021-09-15"}
    }
    context.jellyfin.accounts.return_value = []
    people = context.household.people
    for person_id, name, role in ((SAM, "Sam", Role.ADMIN), (ALEX, "Alex", Role.GENERAL)):
        people.arrived(account(person_id, name))
        people.approve(person_id, role)
    return context


@pytest.fixture
def call(home, unauthed_client):
    """A call for somebody: a person, a header, or the service itself."""

    def send(who: str | None, method: str, path: str, **more):
        header = home.household.people.session(who) if who in (SAM, ALEX) else who
        headers = KEY | ({PERSON_HEADER: header} if header is not None else {})
        return unauthed_client.request(method, f"{API_PREFIX}{path}", headers=headers, **more)

    return send


def code_of(response) -> str:
    return response.json()["code"]


# Every address


def addresses() -> list[tuple[str, str]]:
    return [
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        if path != f"{API_PREFIX}/health"
        for method in methods
    ]


def filled(path: str) -> str:
    values = {"media_type": "movie", "tmdb_id": str(DUNE), "person_id": SAM}
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m[1], "1"), path.removeprefix(API_PREFIX))


def test_every_address_says_who_may_use_it():
    listed = {(method, f"{API_PREFIX}{path}") for method, path in ACCESS}
    assert set(addresses()) == listed


@pytest.mark.parametrize(
    ("method", "path"),
    [
        a
        for a in addresses()
        if access_of(*a) in (Access.ADMIN, Access.ADMIN_ON_WEB, Access.SERVICE, Access.SELF)
    ],
)
def test_a_general_user_is_refused(call, method, path):
    response = call(ALEX, method, filled(path))
    assert (response.status_code, code_of(response)) == (403, "ADMIN_ONLY")


@pytest.mark.parametrize(
    ("method", "path"), [a for a in addresses() if access_of(*a) is not Access.SERVICE]
)
def test_nothing_works_without_a_person(call, method, path):
    assert call(None, method, filled(path)).status_code == 401


@pytest.mark.parametrize(("method", "path"), addresses())
def test_a_made_up_person_is_signed_out(call, method, path):
    for header in ("", "nobody", f"{SAM}.wrong", f"{SAM}.", f"discord:{DISCORD}", "Emergency"):
        response = call(header, method, filled(path))
        assert (response.status_code, code_of(response)) == (401, "SIGNED_OUT")


def test_the_person_is_only_believed_with_the_key(unauthed_client):
    headers = {PERSON_HEADER: "emergency"}
    assert unauthed_client.get(f"{API_PREFIX}/household", headers=headers).status_code == 403


# Signing in


def signs_in(call, name="Kim", address="10.0.0.2"):
    body = {"account_name": name, "password": "a-secret", "address": address}
    return call(None, "POST", "/household/sign-in", json=body)


def test_somebody_new_waits_until_an_admin_lets_them_in(call, home):
    home.jellyfin.check_account.return_value = account(KIM, "Kim")
    body = signs_in(call).json()
    assert (body["state"], body["session"], body["admins"]) == ("waiting", None, ["Sam"])
    waiting = home.household.people.session(KIM)
    assert call(waiting, "GET", "/household/me").status_code == 401

    assert call(SAM, "POST", f"/household/{KIM}/approve", json={"role": "general"}).is_success
    assert call(waiting, "GET", "/household/me").status_code == 401
    session = signs_in(call).json()["session"]
    me = call(session, "GET", "/household/me").json()
    assert (me["name"], me["role"], me["person"]["id"]) == ("Kim", "general", KIM)


def test_another_device_does_not_sign_out_the_first(call, home):
    home.jellyfin.check_account.return_value = account(ALEX, "Alex")
    first = signs_in(call).json()["session"]
    signs_in(call)
    assert call(first, "GET", "/household/me").is_success


def test_approving_twice_keeps_the_role_and_the_session(call, home):
    before = home.household.people.session(ALEX)
    call(SAM, "POST", f"/household/{ALEX}/approve", json={"role": "admin"})
    assert home.household.people.get(ALEX).role is Role.GENERAL
    assert home.household.people.session(ALEX) == before


def refused(code=ErrorCode.SIGN_IN_REFUSED) -> AppException:
    return AppException(status_code=401, code=code, detail="no")


def test_five_wrong_passwords_then_a_wait(call, home):
    home.jellyfin.check_account.side_effect = refused()
    names = ["Kim", "kim", " KIM", "Kim ", "kIm"]
    assert [signs_in(call, name).status_code for name in names] == [401] * TRIES_PER_NAME
    response = signs_in(call)
    assert (response.status_code, code_of(response)) == (429, "TOO_MANY_TRIES")
    assert signs_in(call, "Lee").status_code == 401
    assert home.jellyfin.check_account.await_count == TRIES_PER_NAME + 1


def test_twenty_wrong_passwords_from_one_address(call, home):
    home.jellyfin.check_account.side_effect = refused()
    assert {signs_in(call, f"n{i}").status_code for i in range(20)} == {401}
    assert signs_in(call, "n21").status_code == 429
    assert signs_in(call, "n21", address="10.0.0.3").status_code == 401


def test_many_at_once_do_not_get_past_the_limit(home):
    home.jellyfin.check_account.side_effect = refused()
    request = SignInRequest(account_name="Kim", password="x", address="10.0.0.2")

    async def all_at_once():
        return await asyncio.gather(
            *(home.household.sign_in(request) for _ in range(12)), return_exceptions=True
        )

    codes = [error.code for error in asyncio.run(all_at_once())]
    assert codes.count(ErrorCode.SIGN_IN_REFUSED) == TRIES_PER_NAME


def test_only_a_refused_password_counts_and_only_for_a_while():
    now = 0.0
    tries = Tries(clock=lambda: now)

    def fail(code):
        with pytest.raises(AppException) as error, tries.one("Kim", "here"):
            raise refused(code)
        return error.value.code

    for _ in range(10):
        assert fail(ErrorCode.DOWNSTREAM_UNAVAILABLE) is ErrorCode.DOWNSTREAM_UNAVAILABLE
    for _ in range(TRIES_PER_NAME):
        fail(ErrorCode.SIGN_IN_REFUSED)
    assert fail(ErrorCode.SIGN_IN_REFUSED) is ErrorCode.TOO_MANY_TRIES
    now = float(TRIES_WINDOW_SECONDS)
    with tries.one("Kim", "here"):
        pass


def test_a_password_is_never_repeated(call):
    body = {"account_name": "", "password": "a-secret", "address": "x", "session": "a-secret"}
    response = call(None, "POST", "/household/sign-in", json=body)
    assert response.status_code == 422
    assert "a-secret" not in response.text


# Removed, disabled, last admin


def test_removing_signs_out_everywhere(call, home):
    session = home.household.people.session(ALEX)
    assert call(SAM, "DELETE", f"/household/{ALEX}").status_code == 204
    assert call(session, "GET", "/household/me").status_code == 401
    assert call(SAM, "DELETE", f"/household/{ALEX}").status_code == 404


async def test_a_disabled_or_deleted_account_is_signed_out(call, home):
    home.household.people.arrived(account(KIM, "Kim"))
    home.jellyfin.accounts.return_value = [
        account(SAM, "Samuel"),
        account(ALEX, "Alex", is_enabled=False),
    ]
    await home.household.follow_accounts()
    assert call(ALEX, "GET", "/household/me").status_code == 401
    people = call(SAM, "GET", "/household").json()["people"]
    assert [(p["account_name"], p["is_enabled"]) for p in people] == [
        ("Alex", False),
        ("Samuel", True),
    ]


@pytest.mark.parametrize("answer", [[], RuntimeError("down")])
async def test_no_answer_from_jellyfin_signs_nobody_out(call, home, answer):
    home.jellyfin.accounts = (
        AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock()
    )
    if isinstance(answer, list):
        home.jellyfin.accounts.return_value = answer
    await home.household.follow_accounts()
    assert call(ALEX, "GET", "/household/me").is_success


async def test_an_old_session_ends_with_the_account(call, home):
    before = home.household.people.session(ALEX)
    for is_enabled in (False, True):
        home.jellyfin.accounts.return_value = [
            account(SAM, "Sam"),
            account(ALEX, "Alex", is_enabled=is_enabled),
        ]
        await home.household.follow_accounts()
    assert call(before, "GET", "/household/me").status_code == 401
    assert call(ALEX, "GET", "/household/me").is_success


def test_signing_out_on_every_device(call, home):
    before = home.household.people.session(ALEX)
    assert call(ALEX, "POST", f"/household/{SAM}/sign-out").status_code == 403
    assert call(ALEX, "POST", f"/household/{ALEX}/sign-out").status_code == 204
    assert call(before, "GET", "/household/me").status_code == 401


def test_who_may_use_medialab_is_not_decided_from_discord(call, home):
    on_discord(home)
    call(SAM, "PUT", f"/household/{SAM}", json={"discord_user_id": DISCORD})
    home.household.people.arrived(account(KIM, "Kim"))
    admin = f"discord:{DISCORD}"
    assert call(admin, "GET", "/household").is_success
    for method, path, body in (
        ("POST", f"/household/{KIM}/approve", {"role": "admin"}),
        ("DELETE", f"/household/{ALEX}", None),
        ("PUT", f"/household/{ALEX}", {"role": "admin"}),
        ("PUT", f"/household/{ALEX}", {"discord_user_id": ""}),
        ("POST", "/bot/people/5/approve", None),
        ("DELETE", f"/bot/people/{DISCORD}", None),
    ):
        assert code_of(call(admin, method, path, json=body)) == "ADMIN_ONLY", path
    assert call(admin, "PUT", f"/household/{SAM}", json={"name": "Sammy"}).is_success


def test_the_last_admin_stays(call, home):
    assert call(SAM, "DELETE", f"/household/{SAM}").status_code == 409
    assert call(SAM, "PUT", f"/household/{SAM}", json={"role": "general"}).status_code == 409
    call(SAM, "PUT", f"/household/{ALEX}", json={"role": "admin"})
    assert call(ALEX, "PUT", f"/household/{SAM}", json={"role": "general"}).is_success
    with pytest.raises(LastAdminError):
        home.household.people.remove(ALEX)


# Profile


def test_a_general_user_changes_only_their_own_name(call):
    assert call(ALEX, "PUT", f"/household/{ALEX}", json={"name": "Al"}).json()["name"] == "Al"
    for body in ({"role": "admin"}, {"name": "x", "discord_user_id": DISCORD}):
        assert code_of(call(ALEX, "PUT", f"/household/{ALEX}", json=body)) == "ADMIN_ONLY"
    assert call(ALEX, "GET", "/household/me").json()["name"] == "Al"


def test_a_picture_is_kept_in_jellyfin(call, home):
    home.jellyfin.save_account_picture.return_value = account(ALEX, "Alex", picture_tag="t1")
    saved = call(ALEX, "PUT", f"/household/{ALEX}/picture", content=b"picture")
    assert saved.json()["picture_tag"] == "t1"
    home.jellyfin.save_account_picture.assert_awaited_once_with(ALEX, b"picture")
    home.jellyfin.account_picture.return_value = (b"small", "image/jpeg")
    shown = call(SAM, "GET", f"/household/{ALEX}/picture")
    assert (shown.content, shown.headers["content-type"]) == (b"small", "image/jpeg")
    assert call(ALEX, "DELETE", f"/household/{ALEX}/picture").json()["picture_tag"] is None
    assert call(SAM, "GET", f"/household/{KIM}/picture").status_code == 404


def test_a_picture_that_is_too_large(call, home, mocker):
    mocker.patch("medialab_orchestrator.routers.household.PICTURE_MAX_BYTES", 3)
    assert call(ALEX, "PUT", f"/household/{ALEX}/picture", content=b"1234").status_code == 413
    home.jellyfin.save_account_picture.assert_not_awaited()


# Discord


def on_discord(home, approve=True) -> str:
    home.bot_people.seen(DISCORD, "alex_d", "Alex D")
    if approve:
        home.bot_people.approve(DISCORD)
    return f"discord:{DISCORD}"


def test_a_discord_person_needs_approval_and_is_a_general_user(call, home):
    who = on_discord(home, approve=False)
    assert call(who, "GET", "/household/me").status_code == 401
    home.bot_people.approve(DISCORD)
    me = call(who, "GET", "/household/me").json()
    assert (me["name"], me["role"], me["person"]) == ("Alex D", "general", None)


def test_connecting_discord_moves_what_they_added(call, home):
    who = on_discord(home)
    call(who, "PUT", f"/watchlist/movie/{DUNE}", json={"title": "Dune"})
    connected = call(SAM, "PUT", f"/household/{ALEX}", json={"discord_user_id": DISCORD})
    assert connected.json()["discord_user_id"] == DISCORD
    assert call(who, "GET", "/household/me").json()["person"]["id"] == ALEX
    assert home.watchlist.get(MediaType.MOVIE, DUNE).added_by.id == ALEX
    again = call(SAM, "PUT", f"/household/{SAM}", json={"discord_user_id": DISCORD})
    assert (again.status_code, "Alex" in again.json()["detail"]) == (409, True)


def test_a_removed_or_disabled_person_is_out_of_discord_too(call, home):
    who = on_discord(home)
    call(SAM, "PUT", f"/household/{ALEX}", json={"discord_user_id": DISCORD})
    home.household.people.follow_accounts([account(SAM, "Sam")])
    assert call(who, "GET", "/household/me").status_code == 401
    home.household.people.follow_accounts([account(SAM, "Sam"), account(ALEX, "Alex")])
    call(SAM, "DELETE", f"/household/{ALEX}")
    assert call(who, "GET", "/household/me").status_code == 401


def test_removing_the_discord_person_disconnects_them(call, home):
    on_discord(home)
    call(SAM, "PUT", f"/household/{ALEX}", json={"discord_user_id": DISCORD})
    call(SAM, "DELETE", f"/bot/people/{DISCORD}")
    assert home.household.people.get(ALEX).discord_user_id is None


# Whose a title is


def add_movie(call, who, level="download"):
    call(who, "PUT", f"/watchlist/movie/{DUNE}", json={"title": "Dune"})
    body = {"level": level, "resolution": "720p"}
    return call(who, "PUT", f"/watchlist/movie/{DUNE}/follow", json=body)


def test_a_general_user_adds_a_title_and_may_remove_it(call, home):
    home.torrent.movie_availability.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    body = add_movie(call, ALEX).json()
    assert (body["added_by"]["name"], body["movie"]["paused"]) == ("Alex", False)
    assert body["movie"]["resolution"] != "720p"
    assert call(ALEX, "DELETE", f"/watchlist/movie/{DUNE}").status_code == 204


def test_news_only_is_refused_and_starts_nothing(call, home):
    response = add_movie(call, ALEX, level="updates")
    assert (response.status_code, code_of(response)) == (403, "ADMIN_ONLY")
    assert home.watchlist.get(MediaType.MOVIE, DUNE).movie is None


def test_a_title_of_somebody_else_stays_theirs(call, home):
    home.torrent.movie_availability.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    add_movie(call, SAM)
    response = add_movie(call, ALEX)
    assert (response.status_code, code_of(response)) == (403, "NOT_YOURS")
    assert "Sam" in response.json()["detail"]
    for method, path in (
        ("DELETE", f"/watchlist/movie/{DUNE}"),
        ("DELETE", f"/watchlist/movie/{DUNE}/follow"),
        ("DELETE", f"/coming-up/movie/{DUNE}"),
        ("POST", f"/watchlist/movie/{DUNE}/retry"),
    ):
        assert code_of(call(ALEX, method, path)) == "NOT_YOURS"
    assert home.watchlist.get(MediaType.MOVIE, DUNE).added_by.id == SAM


def test_an_old_title_belongs_to_the_admins(call, home):
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"))
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    response = call(ALEX, "DELETE", f"/watchlist/movie/{DUNE}")
    assert "An admin added this title" in response.json()["detail"]


def test_a_title_with_updates_only_can_be_taken_over(call, home):
    home.torrent.movie_availability.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    add_movie(call, SAM, level="updates")
    assert add_movie(call, ALEX).json()["added_by"]["id"] == ALEX


def test_an_admin_changes_a_title_without_taking_it(call, home):
    home.torrent.movie_availability.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    add_movie(call, ALEX)
    assert add_movie(call, SAM).json()["added_by"]["id"] == ALEX


def test_downloads_of_one_title_only(call):
    assert code_of(call(ALEX, "GET", "/jobs")) == "ADMIN_ONLY"
    assert call(ALEX, "GET", f"/jobs?media_type=movie&tmdb_id={DUNE}").is_success


def test_notifications_are_new_to_each_person(call, home):
    home.notices.finish_job(
        home.store.create_job(
            torrent_hash="d" * 40, release_name="dune", media_type=MediaType.MOVIE, tmdb_id=DUNE
        ).id,
        "off",
    )
    newest = home.notifications.list()[0].id
    call(SAM, "POST", "/notifications/seen", json={"up_to": newest})
    counts = [call(who, "GET", "/notifications/count").json()["new"] for who in (SAM, ALEX)]
    assert counts == [0, 1]


# Limits


def found(gigabytes: float) -> dict:
    return {
        "fileName": "Dune.2021.1080p",
        "fileUrl": f"magnet:?xt=urn:btih:{'e' * 40}",
        "nbSeeders": 90,
        "fileSize": int(gigabytes * BYTES_PER_GB),
    }


BEST = {"media_type": "movie", "tmdb_id": DUNE, "title": "Dune", "year": 2021}


@pytest.fixture
def finds(home, mocker):
    home.torrent.download.return_value = {"torrent_hash": "e" * 40}
    home.torrent.title_detail.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    home.torrent.movie_availability.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    mocker.patch.object(home.follow_poller.copies, "of_movie", AsyncMock(return_value=[]))

    def of(gigabytes):
        home.torrent.pick_torrent.return_value = found(gigabytes)

    return of


def test_a_download_within_the_limits_starts(call, home, finds):
    finds(20)
    body = call(ALEX, "POST", "/download/best", json=BEST).json()
    job = home.store.get_job_by_id(body["job_id"])
    assert (job.added_by, job.size_bytes) == (ALEX, 20 * BYTES_PER_GB)


@pytest.mark.parametrize(("free", "size", "reason"), [(1000, 101, "size"), (60, 11, "disk")])
def test_a_download_over_a_limit_waits(call, home, finds, mocker, free, size, reason):
    mocker.patch.object(
        limits_module.shutil, "disk_usage", return_value=Usage(0, 0, free * BYTES_PER_GB)
    )
    finds(size)
    body = call(ALEX, "POST", "/download/best", json=BEST).json()
    assert (body["job_id"], body["waits_for_admin"]) == (None, True)
    home.torrent.download.assert_not_awaited()
    page = call(SAM, "GET", "/coming-up").json()
    [item] = page["attention"]
    assert (item["kind"], item["limit"]) == ("over_limit", reason)
    assert item["added_by"]["name"] == "Alex"
    own = call(ALEX, "GET", "/coming-up").json()
    assert own["attention"] == []
    assert [c["waits_for_admin"] for c in own["waiting"]] == [True]


def test_downloads_that_never_started_do_not_count(call, home, finds):
    finds(60)
    home.torrent.download.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    for _ in range(3):
        assert not call(ALEX, "POST", "/download/best", json=BEST).is_success
    home.torrent.download.side_effect = None
    assert call(ALEX, "POST", "/download/best", json=BEST).json()["job_id"]


def test_cancelled_while_the_downloader_refuses(call, home, finds):
    finds(20)

    async def cancelled_then_refused(**_):
        [job] = home.store.list_jobs()
        home.store.update_job(job.id, status=JobStatus.DELETED)
        raise refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)

    home.torrent.download.side_effect = cancelled_then_refused
    assert not call(ALEX, "POST", "/download/best", json=BEST).is_success
    assert [job.status for job in home.store.list_jobs()] == [JobStatus.DELETED]


def test_the_name_of_a_title_comes_from_tmdb(call, home, finds):
    finds(20)
    call(ALEX, "POST", "/download/best", json=BEST | {"title": "Something Else", "year": 1990})
    asked = home.torrent.pick_torrent.await_args
    assert (asked.kwargs["title"], asked.kwargs["year"]) == ("Dune", 2021)
    call(ALEX, "PUT", f"/watchlist/movie/{DUNE}", json={"title": "Something Else"})
    listed = home.watchlist.get(MediaType.MOVIE, DUNE)
    assert (listed.title, listed.year) == ("Dune", "2021")
    home.torrent.tmdb_detail.return_value = {"data": {}}
    assert call(ALEX, "PUT", "/watchlist/movie/5", json={"title": "x"}).status_code == 404


def test_a_movie_in_the_library_asks_a_general_user_nothing(call, home, finds):
    home.follow_poller.copies.to_replace = AsyncMock(side_effect=refused(ErrorCode.COPY_IN_LIBRARY))
    assert code_of(call(ALEX, "POST", "/download/best", json=BEST)) == "ALREADY_DOWNLOADED"
    assert code_of(call(SAM, "POST", "/download/best", json=BEST)) == "COPY_IN_LIBRARY"


def test_whoever_asked_first_keeps_the_request(home):
    requests = home.limits.requests
    single = LimitRequest(
        MediaType.MOVIE, DUNE, None, None, False, "Dune", 2021, ALEX, LimitReason.SIZE, 1
    )
    requests.ask(single)
    requests.ask(single._replace(owner_id=KIM))
    assert [r.owner_id for r in requests.all()] == [ALEX]
    requests.ask(single._replace(owner_id=KIM, is_listed=True))
    requests.ask(single)
    assert [(r.owner_id, r.is_listed) for r in requests.all()] == [(KIM, True)]


def test_an_admin_has_no_limit(call, home, finds):
    finds(500)
    assert call(SAM, "POST", "/download/best", json=BEST).json()["job_id"]


async def test_what_was_added_before_counts_for_a_title(home):
    def added(owner, gigabytes, status):
        job = home.store.create_job(
            release_name="x",
            media_type=MediaType.SHOW,
            tmdb_id=SHOW,
            added_by=owner,
            size_bytes=gigabytes * BYTES_PER_GB,
        )
        home.store.update_job(job.id, status=status)

    added(ALEX, 60, JobStatus.DONE)
    added(ALEX, 60, JobStatus.DELETED)
    added(SAM, 60, JobStatus.DONE)

    async def passed(gigabytes):
        return await home.limits.passed_by(ALEX, MediaType.SHOW, SHOW, gigabytes * BYTES_PER_GB)

    assert await passed(40) is None
    assert await passed(41) is LimitReason.SIZE


async def test_running_downloads_count_for_the_disk(home, mocker):
    mocker.patch.object(
        limits_module.shutil, "disk_usage", return_value=Usage(0, 0, 100 * BYTES_PER_GB)
    )
    home.torrent.transfers.return_value = {
        "data": [{"hash": "f" * 40, "size": 40 * BYTES_PER_GB, "progress": 0.5}]
    }

    async def passed(gigabytes):
        return await home.limits.passed_by(ALEX, MediaType.MOVIE, DUNE, gigabytes * BYTES_PER_GB)

    assert await passed(30) is None
    assert await passed(31) is LimitReason.DISK


def decide(call, is_allowed, who=SAM):
    return call(who, "POST", f"/coming-up/movie/{DUNE}/over-limit", json={"is_allowed": is_allowed})


def test_an_admin_lets_a_single_download_pass(call, home, finds):
    finds(200)
    call(ALEX, "POST", "/download/best", json=BEST)
    assert decide(call, True).status_code == 204
    [job] = home.store.list_jobs()
    assert job.added_by == ALEX
    assert decide(call, True).status_code == 409
    assert len(home.store.list_jobs()) == 1


def test_the_question_stays_when_nothing_is_found(call, home, finds):
    finds(200)
    call(ALEX, "POST", "/download/best", json=BEST)
    home.torrent.pick_torrent.return_value = None
    assert decide(call, True).status_code == 409
    assert len(home.limits.requests.all()) == 1


def test_refusing_a_single_download_forgets_it(call, home, finds):
    finds(200)
    call(ALEX, "POST", "/download/best", json=BEST)
    assert decide(call, False).status_code == 204
    assert (home.limits.requests.all(), home.store.list_jobs()) == ([], [])


@pytest.fixture
def listed(home):
    """Dune is on the list for Alex, and the rest of it is over the limit."""
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    home.watchlist.follow_movie(DUNE, MovieFollowRequest(level=FollowLevel.DOWNLOAD))
    ask = LimitRequest(
        MediaType.MOVIE, DUNE, None, None, True, "Dune", 2021, ALEX, LimitReason.SIZE, 1
    )
    home.limits.requests.ask(ask)
    return home


def test_the_rest_of_a_listed_title(call, listed):
    [item] = call(ALEX, "GET", "/watchlist").json()["items"]
    assert item["waits_for_admin"]
    assert decide(call, True).status_code == 204
    assert listed.watchlist.is_rest_allowed(MediaType.MOVIE, DUNE)
    assert listed.limits.requests.all() == []


def test_no_to_the_rest_leaves_it_at_updates(call, listed):
    decide(call, False)
    assert listed.watchlist.get(MediaType.MOVIE, DUNE).movie.paused


def test_a_removed_title_asks_nothing(call, listed):
    call(ALEX, "DELETE", f"/watchlist/movie/{DUNE}")
    assert listed.limits.requests.all() == []


async def test_the_follower_stops_at_the_limit_and_goes_on_when_allowed(home, finds):
    finds(120)
    start = FollowStart(mode=FollowStartMode.BEGINNING)
    home.watchlist.add(MediaType.SHOW, SHOW, WatchlistAddRequest(title="Severance"), added_by=ALEX)
    home.watchlist.follow(SHOW, FollowRequest(start=start, level=FollowLevel.DOWNLOAD))
    item = home.watchlist.get(MediaType.SHOW, SHOW)
    assert not await home.limits.is_rest_kept(
        item, is_allowed=home.watchlist.is_rest_allowed(MediaType.SHOW, SHOW), size_bytes=10**12
    )
    [asked] = home.limits.requests.all()
    assert (asked.is_listed, asked.season, asked.reason) == (True, None, LimitReason.SIZE)
    home.watchlist.allow_rest(MediaType.SHOW, SHOW)
    assert await home.limits.is_rest_kept(
        item, is_allowed=home.watchlist.is_rest_allowed(MediaType.SHOW, SHOW), size_bytes=10**12
    )


# Coming Up, and cancelling


def stuck_job(home, owner, torrent_hash="1" * 40):
    job = home.store.create_job(
        release_name="dune", media_type=MediaType.MOVIE, tmdb_id=DUNE, added_by=owner
    )
    home.store.stamp_hash(job.id, torrent_hash)
    return home.store.update_job(job.id, status=JobStatus.NEEDS_ATTENTION, last_error="x")


def test_their_own_download_of_a_title_of_somebody_else(call, home):
    home.jellyfin.scan.return_value = None
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=SAM)
    assert code_of(call(ALEX, "DELETE", f"/coming-up/movie/{DUNE}")) == "NOT_YOURS"
    mine = stuck_job(home, ALEX)
    body = call(ALEX, "DELETE", f"/coming-up/movie/{DUNE}").json()
    assert (body["is_removed"], body["downloads"]) == (False, 1)
    assert home.store.get_job_by_id(mine.id).status is JobStatus.DELETED
    assert home.watchlist.get(MediaType.MOVIE, DUNE) is not None


def test_what_finishes_while_cancelling_stays(call, home):
    first, second = stuck_job(home, ALEX), stuck_job(home, ALEX, "2" * 40)

    async def finishes(*_, **__):
        home.store.update_job(first.id, status=JobStatus.DONE, placed_paths=["/x/Dune.mkv"])

    home.torrent.remove_transfer.side_effect = finishes
    home.jellyfin.scan.return_value = None
    assert call(ALEX, "DELETE", f"/coming-up/movie/{DUNE}").json()["downloads"] == 1
    assert home.store.get_job_by_id(first.id).status is JobStatus.DONE
    assert home.store.get_job_by_id(second.id).status is JobStatus.DELETED


def test_a_problem_is_a_delay_to_a_general_user(call, home):
    home.torrent.title_detail.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    stuck_job(home, ALEX)
    home.household.people.arrived(account(KIM, "Kim"))
    own = call(ALEX, "GET", "/coming-up").json()
    assert (own["attention"], own["people_waiting"]) == ([], [])
    assert [(c["is_delayed"], c["added_by"]["name"]) for c in own["waiting"]] == [(True, "Alex")]
    page = call(SAM, "GET", "/coming-up").json()
    assert [a["kind"] for a in page["attention"]] == [AttentionKind.STUCK_DOWNLOAD.value]
    assert [p["name"] for p in page["people_waiting"]] == ["Kim"]
    assert page["waiting"] == []


def test_cancelling_deletes_only_their_own_unfinished_downloads(call, home):
    home.jellyfin.scan.return_value = None
    mine, other = stuck_job(home, ALEX), stuck_job(home, SAM, "2" * 40)
    home.watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"), added_by=ALEX)
    done = home.store.create_job(
        release_name="dune", media_type=MediaType.MOVIE, tmdb_id=DUNE, added_by=ALEX
    )
    home.store.update_job(done.id, status=JobStatus.DONE)
    body = call(ALEX, "DELETE", f"/coming-up/movie/{DUNE}").json()
    assert (body["is_removed"], body["downloads"]) == (True, 1)
    after = [home.store.get_job_by_id(job.id).status for job in (mine, other, done)]
    assert after == [JobStatus.DELETED, JobStatus.NEEDS_ATTENTION, JobStatus.DONE]
    assert call(SAM, "DELETE", f"/coming-up/movie/{DUNE}").json()["downloads"] == 1

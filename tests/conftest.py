"""Shared pytest fixtures.

CI isolation: tests use an in-memory SQLite DB and mock both downstream clients
at the client boundary. No ``.env``, no network. The ``app_client`` fixture
overrides the ``get_context`` dependency so the FastAPI app runs against the test
context (in-memory store + AsyncMock clients) with no real lifespan startup.
"""

from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from household_helpers import ALEX, KEY, SAM, Usage, account, found, refused
from medialab_contracts import (
    API_PREFIX,
    EMERGENCY_CALLER,
    PERSON_HEADER,
    LibraryTitlesResponse,
    Role,
    ShowNumbering,
    ShowOrigin,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core import auth
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import ErrorCode
from medialab_orchestrator.services import limits as limits_module
from medialab_orchestrator.services.coming_up import ComingUpReader
from medialab_orchestrator.services.follow import FollowPoller
from medialab_orchestrator.services.household import Household
from medialab_orchestrator.services.releases import ReleaseReader
from medialab_orchestrator.services.storage import BYTES_PER_GB
from medialab_orchestrator.services.tidy import TidyService
from medialab_orchestrator.services.worker import PipelineWorker
from medialab_orchestrator.store import JobStore, WatchlistStore
from medialab_orchestrator.store.attention import AttentionStore, DoneWithStore
from medialab_orchestrator.store.bot_people import BotPeopleStore
from medialab_orchestrator.store.notices import NoticeStore
from medialab_orchestrator.store.notifications import NotificationStore
from medialab_orchestrator.store.releases import ReleaseStore
from medialab_orchestrator.store.tidy import TidyStore

TEST_API_KEY = "test-api-key"
ADMIN_HEADERS = {"X-API-Key": TEST_API_KEY, PERSON_HEADER: EMERGENCY_CALLER}


@pytest.fixture
def store() -> JobStore:
    """A fresh in-memory job store, isolated per test."""
    return JobStore(db_path=":memory:")


@pytest.fixture
def watchlist() -> WatchlistStore:
    """A fresh in-memory watchlist store, isolated per test."""
    return WatchlistStore(db_path=":memory:")


@pytest.fixture
def notifications(store: JobStore) -> NotificationStore:
    return NotificationStore(store)


@pytest.fixture
def notices(store: JobStore, notifications: NotificationStore) -> NoticeStore:
    """Shares the job store's database, as in production."""
    return NoticeStore(store, notifications)


@pytest.fixture
def bot_people(store: JobStore, notices: NoticeStore) -> BotPeopleStore:
    return BotPeopleStore(store, notices)


@pytest.fixture
def torrent_client() -> AsyncMock:
    """Numbering defaults to unmapped (TMDB numbering) so only numbering tests see a map."""
    client = AsyncMock(spec=TorrentDownloaderClient)
    client.transfers.return_value = {"data": []}
    client.show_numbering.side_effect = lambda tmdb_id, group: ShowNumbering(
        tmdb_id=tmdb_id, episodes=[]
    )
    client.show_origin.return_value = ShowOrigin(tmdb_id=0)
    return client


@pytest.fixture
def jellyfin_client() -> AsyncMock:
    """The library is empty unless a test says otherwise. Without an answer from the
    start, the app's background reader could put a made-up one over the test's."""
    client = AsyncMock(spec=JellyfinClient)
    client.library_titles.return_value = LibraryTitlesResponse(titles=[])
    return client


@pytest.fixture
def context(
    store: JobStore,
    notices: NoticeStore,
    notifications: NotificationStore,
    bot_people: BotPeopleStore,
    watchlist: WatchlistStore,
    torrent_client: AsyncMock,
    jellyfin_client: AsyncMock,
) -> AppContext:
    worker = PipelineWorker(
        store=store,
        watchlist=watchlist,
        torrent_client=torrent_client,
        jellyfin_client=jellyfin_client,
        notices=notices,
    )
    follow_poller = FollowPoller(
        store=store,
        watchlist=watchlist,
        torrent_client=torrent_client,
        jellyfin_client=jellyfin_client,
    )
    releases = ReleaseReader(
        store=ReleaseStore(store, notices), watchlist=watchlist, torrent_client=torrent_client
    )
    return AppContext(
        store=store,
        watchlist=watchlist,
        notices=notices,
        notifications=notifications,
        bot_people=bot_people,
        torrent=torrent_client,
        jellyfin=jellyfin_client,
        worker=worker,
        follow_poller=follow_poller,
        releases=releases,
        coming_up=ComingUpReader(
            store=store,
            watchlist=watchlist,
            notifications=notifications,
            releases=releases,
            torrent_client=torrent_client,
        ),
        tidy=TidyService(
            jobs=store,
            store=TidyStore(store),
            torrent_client=torrent_client,
            jellyfin_client=jellyfin_client,
        ),
        household=Household(
            store=store,
            watchlist=watchlist,
            bot_people=bot_people,
            jellyfin_client=jellyfin_client,
            limits=follow_poller.limits,
        ),
        attention=AttentionStore(store),
        done_with=DoneWithStore(store),
    )


@pytest.fixture
def app_client(context: AppContext, mocker) -> Iterator[TestClient]:
    """A TestClient wired to the test context, signed in with the emergency key.

    Patches the auth config so ``X-API-Key`` matches ``TEST_API_KEY``, overrides
    ``get_context`` to return the test context, and disables the real lifespan so
    no production context is built. The ``store`` it shares is the same instance
    the test injected, so assertions can read job rows directly.
    """
    mocker.patch.object(auth.config, "api_key", TEST_API_KEY)
    from medialab_orchestrator import main
    from medialab_orchestrator.main import app

    # main imports build_context by name, so patching deps alone left the real
    # context (and its startup loops) running under the test client.
    mocker.patch.object(main, "build_context", return_value=context)

    app.dependency_overrides[get_context] = lambda: context
    with TestClient(app, headers=ADMIN_HEADERS) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def unauthed_client(context: AppContext, mocker) -> Iterator[TestClient]:
    mocker.patch.object(auth.config, "api_key", TEST_API_KEY)
    from medialab_orchestrator import main
    from medialab_orchestrator.main import app

    # main imports build_context by name, so patching deps alone left the real
    # context (and its startup loops) running under the test client.
    mocker.patch.object(main, "build_context", return_value=context)

    app.dependency_overrides[get_context] = lambda: context
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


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


@pytest.fixture
def finds(home, mocker):
    home.torrent.download.return_value = {"torrent_hash": "e" * 40}
    home.torrent.title_detail.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    home.torrent.movie_availability.side_effect = refused(ErrorCode.DOWNSTREAM_UNAVAILABLE)
    mocker.patch.object(home.follow_poller.copies, "of_movie", AsyncMock(return_value=[]))

    def of(gigabytes):
        home.torrent.pick_torrent.return_value = found(gigabytes)

    return of

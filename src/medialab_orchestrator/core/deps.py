"""Application context and FastAPI dependency providers.

A single ``AppContext`` holds the long-lived collaborators (job and watchlist stores,
downstream clients, worker). It is built at startup (FastAPI ``lifespan``) and stored on
``app.state``; route handlers pull it via the ``get_context`` dependency. Keeping
construction in one place lets tests build a context with mocked clients and an
in-memory store, then override the dependency.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Request

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.services.coming_up import ComingUpReader
from medialab_orchestrator.services.credentials import CredentialLedger, CredentialMonitor
from medialab_orchestrator.services.follow import FollowPoller
from medialab_orchestrator.services.health_poll import HealthPoller
from medialab_orchestrator.services.household import Household
from medialab_orchestrator.services.library_list import LibraryList
from medialab_orchestrator.services.limits import Limits
from medialab_orchestrator.services.releases import ReleaseReader
from medialab_orchestrator.services.tidy import TidyService
from medialab_orchestrator.services.worker import PipelineWorker
from medialab_orchestrator.store import JobStore, WatchlistStore
from medialab_orchestrator.store.attention import AttentionStore, DoneWithStore
from medialab_orchestrator.store.bot_people import BotPeopleStore
from medialab_orchestrator.store.notices import NoticeStore
from medialab_orchestrator.store.notifications import NotificationStore
from medialab_orchestrator.store.releases import ReleaseStore
from medialab_orchestrator.store.tidy import TidyStore

if TYPE_CHECKING:
    from medialab_orchestrator.services.group_answers import GroupAnswers
    from medialab_orchestrator.services.options_search import OptionsSearches
    from medialab_orchestrator.services.quick_add import QuickAdds


@dataclass
class AppContext:
    store: JobStore
    watchlist: WatchlistStore
    notices: NoticeStore
    notifications: NotificationStore
    bot_people: BotPeopleStore
    torrent: TorrentDownloaderClient
    jellyfin: JellyfinClient
    worker: PipelineWorker
    follow_poller: FollowPoller
    releases: ReleaseReader
    coming_up: ComingUpReader
    tidy: TidyService
    household: Household
    attention: AttentionStore
    done_with: DoneWithStore
    poller: HealthPoller | None = None
    credentials: CredentialMonitor | None = None
    library_list: LibraryList = field(init=False)
    quick_adds: QuickAdds = field(init=False)
    group_answers: GroupAnswers = field(init=False)
    options_search: OptionsSearches = field(init=False)

    def __post_init__(self) -> None:
        self.library_list = LibraryList(self.jellyfin)
        # Needs most of the context itself.
        from medialab_orchestrator.services.group_answers import GroupAnswers
        from medialab_orchestrator.services.options_search import OptionsSearches
        from medialab_orchestrator.services.quick_add import QuickAdds

        self.quick_adds = QuickAdds(self)
        self.group_answers = GroupAnswers(self)
        self.options_search = OptionsSearches(self)

    @property
    def limits(self) -> Limits:
        return self.follow_poller.limits


def build_context() -> AppContext:
    """Construct the production context from config."""
    store = JobStore(db_path=config.db_path)
    watchlist = WatchlistStore(db_path=config.db_path)
    notifications = NotificationStore(store)
    notices = NoticeStore(store, notifications)
    torrent = TorrentDownloaderClient()
    jellyfin = JellyfinClient()
    worker = PipelineWorker(
        store=store,
        watchlist=watchlist,
        torrent_client=torrent,
        jellyfin_client=jellyfin,
        notices=notices,
    )
    # Budgets are read from config on every tick so runtime settings apply live.
    poller = HealthPoller(store=store, torrent_client=torrent, worker=worker)
    follow_poller = FollowPoller(
        store=store, watchlist=watchlist, torrent_client=torrent, jellyfin_client=jellyfin
    )
    credentials = CredentialMonitor(
        torrent_client=torrent,
        jellyfin_client=jellyfin,
        ledger=CredentialLedger(Path(config.credentials_path)),
    )
    releases = ReleaseReader(
        store=ReleaseStore(store, notices), watchlist=watchlist, torrent_client=torrent
    )
    bot_people = BotPeopleStore(store, notices)
    return AppContext(
        store=store,
        watchlist=watchlist,
        notices=notices,
        notifications=notifications,
        bot_people=bot_people,
        torrent=torrent,
        jellyfin=jellyfin,
        worker=worker,
        follow_poller=follow_poller,
        releases=releases,
        coming_up=ComingUpReader(
            store=store,
            watchlist=watchlist,
            notifications=notifications,
            releases=releases,
            torrent_client=torrent,
        ),
        tidy=TidyService(
            jobs=store, store=TidyStore(store), torrent_client=torrent, jellyfin_client=jellyfin
        ),
        household=Household(
            store=store,
            watchlist=watchlist,
            bot_people=bot_people,
            jellyfin_client=jellyfin,
            limits=follow_poller.limits,
        ),
        attention=AttentionStore(store),
        done_with=DoneWithStore(store),
        poller=poller,
        credentials=credentials,
    )


def get_context(request: Request) -> AppContext:
    """Dependency: the AppContext stashed on app.state at startup."""
    return request.app.state.context

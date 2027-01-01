"""The follow poll: wanted-episode computation, the tick, the way down from a
whole series to single episodes, and the episode view, Retry and Check now routes."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, AsyncMock, MagicMock

import httpx
import pytest
from medialab_contracts import (
    Episode,
    EpisodeState,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    FollowState,
    LibraryEpisodesResponse,
    LibraryTmdbIdsResponse,
    MediaType,
    MissReason,
    NumberingMode,
    Season,
    SeasonFollowMode,
    SeriesEpisodesResponse,
    ShowBrowseResponse,
    SubmissionState,
    WatchlistAddRequest,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.clients import torrent_downloader
from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import follow as follow_module
from medialab_orchestrator.services import notify, spots
from medialab_orchestrator.services.follow import (
    FollowPoller,
    annotate_follow,
    episode_code,
    is_complete,
    pack_eligible,
    season_code,
    wanted_episodes,
)
from medialab_orchestrator.store import JobStatus, JobStore, Verdict, WatchlistStore
from medialab_orchestrator.store.watchlist import LookingFor

SHOW_ID = 1396
OTHER_SHOW_ID = 2
TITLE = "Breaking Bad"
# Early in the day, so an episode dated today is still inside the default delay.
NOW = datetime(2026, 9, 27, 6, 0, tzinfo=UTC)
TODAY = NOW.date()
DELAY_HOURS = 12
# The poll reads the real clock, so what still has to air is far ahead of it.
FAR_AHEAD = -36500
GONE_HASH = "a" * 40
WEBHOOK_URL = "https://discord.example/webhook"
RESOLUTION = "720p"
MIN_SEEDERS = 50
PER_TICK = 2
PACK_SEEDERS = 20
PACK_TIMEOUT = 30
RETRY_TIMEOUT = 90
RETRY_SEEDERS = 5
DETAIL = {
    "status": "success",
    "data": {"name": TITLE, "first_air_date": "2008-01-20", "poster_path": None, "overview": ""},
}


def _episode(season: int, episode: int, days_ago: int | None, **flags) -> EpisodeState:
    air_date = TODAY - timedelta(days=days_ago) if days_ago is not None else None
    return EpisodeState(season=season, episode=episode, air_date=air_date, **flags)


def _browse(*episodes: EpisodeState, tmdb_id: int = SHOW_ID) -> ShowBrowseResponse:
    return ShowBrowseResponse(
        tmdb_id=tmdb_id,
        title=TITLE,
        seasons=[Season(season=1), Season(season=2)],
        episodes=list(episodes),
    )


def _listing(
    *episodes: EpisodeState, next_episode: Episode | None = None
) -> SeriesEpisodesResponse:
    """What the downloader returns; browse_show derives the state itself."""
    return SeriesEpisodesResponse(
        tmdb_id=SHOW_ID,
        status="Returning",
        seasons=[Season(season=1), Season(season=2)],
        episodes=[Episode(**e.model_dump(include=set(Episode.model_fields))) for e in episodes],
        next_episode=next_episode,
    )


def _follow(
    mode: FollowStartMode = FollowStartMode.BEGINNING, *, followed_days_ago: int = 30, **start
) -> FollowState:
    return FollowState(
        start=FollowStart(mode=mode, **start),
        resolution=RESOLUTION,
        followed_at=NOW - timedelta(days=followed_days_ago),
    )


def _wanted(
    browse: ShowBrowseResponse, follow: FollowState, submissions: dict | None = None
) -> list[tuple[int, int]]:
    episodes = wanted_episodes(browse, follow, submissions or {}, now=NOW, delay_hours=DELAY_HOURS)
    return [(e.season, e.episode) for e in episodes]


class TestWantedEpisodes:
    def test_beginning_wants_every_aired_episode_in_air_order(self):
        browse = _browse(_episode(2, 1, 3), _episode(1, 2, 10), _episode(1, 1, 20))
        assert _wanted(browse, _follow()) == [(1, 1), (1, 2), (2, 1)]

    def test_from_starts_at_the_season_and_episode_inclusive(self):
        browse = _browse(
            _episode(1, 5, 40), _episode(2, 4, 30), _episode(2, 5, 20), _episode(3, 1, 10)
        )
        follow = _follow(FollowStartMode.FROM, season=2, episode=5)
        assert _wanted(browse, follow) == [(2, 5), (3, 1)]

    def test_new_only_includes_the_follow_day(self):
        browse = _browse(_episode(1, 1, 8), _episode(1, 2, 7), _episode(1, 3, 6))
        follow = _follow(FollowStartMode.NEW_ONLY, followed_days_ago=7)
        assert _wanted(browse, follow) == [(1, 2), (1, 3)]

    def test_chosen_seasons_are_whole_and_new_episodes_come_along(self):
        browse = _browse(
            _episode(1, 1, 90), _episode(2, 1, 60), _episode(3, 1, 40), _episode(3, 2, 5)
        )
        follow = _follow(FollowStartMode.SEASONS, seasons=[2])
        assert _wanted(browse, follow) == [(2, 1), (3, 2)]

    @pytest.mark.parametrize(
        ("mode", "start", "wanted"),
        [
            (FollowStartMode.BEGINNING, {}, [(1, 1), (2, 1)]),
            (FollowStartMode.FROM, {"season": 2, "episode": 1}, [(2, 1)]),
            # The rest of a season that is still running belongs to it.
            (FollowStartMode.SEASONS, {"seasons": [2]}, [(2, 1), (2, 2)]),
            (FollowStartMode.SEASONS, {"seasons": [1]}, [(1, 1)]),
        ],
    )
    def test_without_new_episodes_only_what_was_out_is_wanted(self, mode, start, wanted):
        browse = _browse(_episode(1, 1, 90), _episode(2, 1, 40), _episode(2, 2, 5))
        follow = _follow(mode, **start).model_copy(update={"new_episodes": False})
        assert _wanted(browse, follow) == wanted

    def test_specials_are_never_wanted(self):
        browse = _browse(_episode(0, 1, 10), _episode(1, 1, 10))
        assert _wanted(browse, _follow()) == [(1, 1)]

    def test_unaired_and_undated_episodes_are_not_wanted(self):
        browse = _browse(_episode(1, 1, 10), _episode(1, 2, -1), _episode(1, 3, None))
        assert _wanted(browse, _follow()) == [(1, 1)]

    def test_the_delay_holds_a_fresh_episode_back(self):
        fresh = EpisodeState(season=1, episode=1, air_date=TODAY)
        browse = _browse(fresh)
        assert wanted_episodes(browse, _follow(), {}, now=NOW, delay_hours=DELAY_HOURS) == []
        later = NOW + timedelta(hours=DELAY_HOURS)
        assert wanted_episodes(browse, _follow(), {}, now=later, delay_hours=DELAY_HOURS) == [fresh]
        assert wanted_episodes(browse, _follow(), {}, now=NOW, delay_hours=0) == [fresh]

    def test_library_and_queued_episodes_are_not_wanted(self):
        browse = _browse(
            _episode(1, 1, 10, in_library=True),
            _episode(1, 2, 10, queued_job_id="job-1"),
            _episode(1, 3, 10),
        )
        assert _wanted(browse, _follow()) == [(1, 3)]

    @pytest.mark.parametrize("state", [SubmissionState.SUBMITTED, SubmissionState.IGNORED])
    def test_any_submission_blocks(self, state: SubmissionState):
        browse = _browse(_episode(1, 1, 10), _episode(1, 2, 10))
        assert _wanted(browse, _follow(), {(1, 1): (state, "job-1")}) == [(1, 2)]

    def test_annotate_sets_submitted_and_wanted(self):
        browse = _browse(_episode(1, 1, 10), _episode(1, 2, 10), _episode(1, 3, -1))
        submissions = {(1, 1): (SubmissionState.IGNORED, "job-1")}
        annotated = annotate_follow(
            browse, _follow(), submissions, now=NOW, delay_hours=DELAY_HOURS
        )
        by_key = {(e.season, e.episode): (e.submitted, e.wanted) for e in annotated.episodes}
        assert by_key == {
            (1, 1): (SubmissionState.IGNORED, False),
            (1, 2): (None, True),
            (1, 3): (None, False),
        }

    def test_episode_code(self):
        assert episode_code(2, 5) == "S02E05"
        assert episode_code(12, 105) == "S12E105"


def _pick(season: int, episode: int) -> dict:
    return {
        "fileName": f"Show.S{season:02d}E{episode:02d}.720p",
        "fileUrl": f"magnet:?xt=urn:btih:{season}{episode}",
        "nbSeeders": 80,
    }


@pytest.fixture
def poller(
    store: JobStore,
    watchlist: WatchlistStore,
    torrent_client: AsyncMock,
    jellyfin_client: AsyncMock,
) -> FollowPoller:
    return FollowPoller(
        store=store,
        watchlist=watchlist,
        torrent_client=torrent_client,
        jellyfin_client=jellyfin_client,
    )


@pytest.fixture
def followed(
    watchlist: WatchlistStore, torrent_client: AsyncMock, jellyfin_client: AsyncMock, mocker
) -> WatchlistItem:
    """One followed show from the beginning with three aired episodes, none
    picked yet, the settings pinned and the webhook unset."""
    mocker.patch.object(follow_module.config, "follow_delay_hours", DELAY_HOURS)
    mocker.patch.object(follow_module.config, "follow_minimum_seeders", MIN_SEEDERS)
    mocker.patch.object(follow_module.config, "follow_max_submissions_per_tick", PER_TICK)
    mocker.patch.object(follow_module.config, "discord_notify_webhook_url", None)
    mocker.patch.object(follow_module.config, "follow_pack_minimum_seeders", PACK_SEEDERS)
    mocker.patch.object(follow_module.config, "follow_pack_timeout_seconds", PACK_TIMEOUT)
    mocker.patch.object(follow_module.config, "follow_pack_retry_timeout_seconds", RETRY_TIMEOUT)
    mocker.patch.object(follow_module.config, "follow_pack_retry_minimum_seeders", RETRY_SEEDERS)
    # Season 1 still has an unaired episode and season 2 has a next episode
    # coming, so every season takes the episode path here.
    torrent_client.series_episodes.return_value = _listing(
        _episode(1, 2, 10),
        _episode(1, 1, 20),
        _episode(1, 3, None),
        _episode(2, 1, 5),
        next_episode=Episode(season=2, episode=2, air_date=TODAY + timedelta(days=7)),
    )
    torrent_client.tmdb_detail.return_value = DETAIL
    torrent_client.download.side_effect = lambda **kw: {
        "torrent_hash": hashlib.sha1(kw["source_url"].encode()).hexdigest()
    }
    torrent_client.pick_torrent.return_value = None
    jellyfin_client.library_episodes.return_value = LibraryEpisodesResponse(
        tmdb_id=SHOW_ID, episodes=[]
    )
    jellyfin_client.library_tmdb_ids.return_value = LibraryTmdbIdsResponse(
        media_type=MediaType.SHOW, tmdb_ids=[]
    )
    watchlist.add(MediaType.SHOW, SHOW_ID, WatchlistAddRequest(title=TITLE))
    return watchlist.follow(
        SHOW_ID,
        FollowRequest(start=FollowStart(mode=FollowStartMode.BEGINNING), resolution=RESOLUTION),
    )


def _downloader_down() -> AppException:
    return AppException(status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down")


@pytest.mark.usefixtures("followed")
class TestTick:
    async def test_submits_in_air_order_and_records_each(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), _pick(1, 2)]
        await poller.tick()
        jobs = sorted(store.list_jobs(), key=lambda j: (j.season, j.episode))
        assert [(j.season, j.episode) for j in jobs] == [(1, 1), (1, 2)]
        assert all(j.media_type is MediaType.SHOW and j.tmdb_id == SHOW_ID for j in jobs)
        assert jobs[0].release_name == "Show.S01E01.720p"
        assert jobs[0].status is JobStatus.DOWNLOAD_SUBMITTED
        assert watchlist.submissions(SHOW_ID) == {
            (1, 1): (SubmissionState.SUBMITTED, jobs[0].id),
            (1, 2): (SubmissionState.SUBMITTED, jobs[1].id),
        }
        torrent_client.download.assert_any_await(
            source_url="magnet:?xt=urn:btih:11", media_type=MediaType.SHOW, tmdb_id=SHOW_ID
        )

    async def test_what_was_not_found_is_counted(
        self, poller: FollowPoller, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), None, None]
        await poller.tick()
        assert len(watchlist.looking_for()[SHOW_ID].episodes) == 2
        torrent_client.pick_torrent.side_effect = [_pick(1, 2)]
        await poller.tick()
        assert len(watchlist.looking_for()[SHOW_ID].episodes) == 1

    async def test_a_check_ends_in_time_and_the_next_goes_on_from_there(
        self, poller: FollowPoller, torrent_client, mocker
    ):
        clock = [1.0]
        mocker.patch.object(follow_module, "monotonic", lambda: clock[0])

        async def in_vain(*_, **__):
            clock[0] += follow_module.LOOK_SECONDS_PER_CHECK / 2

        torrent_client.pick_torrent.side_effect = in_vain
        looked_for = []
        for _ in range(3):
            await poller.tick()
            looked_for.append([c[:2] for c in _pick_calls(torrent_client)])
            torrent_client.pick_torrent.reset_mock()
        assert looked_for == [[(1, 1), (1, 2)], [(2, 1), (1, 1)], [(1, 2), (2, 1)]]

    async def test_pick_passes_title_scope_resolution_and_seeder_floor(
        self, poller: FollowPoller, torrent_client
    ):
        await poller.tick()
        torrent_client.pick_torrent.assert_any_await(
            TITLE,
            season=1,
            episode=1,
            resolution=RESOLUTION,
            min_seeders=MIN_SEEDERS,
            absolute=None,
            prefer_multi_audio=False,
            aired=TODAY - timedelta(days=20),
            title=TITLE,
            year=2008,
            tmdb_id=SHOW_ID,
            exclude=[],
            on_miss=ANY,
        )

    async def test_why_an_episode_was_not_found_is_kept(
        self, poller: FollowPoller, torrent_client, watchlist: WatchlistStore
    ):
        async def nothing(*_, on_miss, **__):
            on_miss(MissReason.FEW_SHARERS)

        torrent_client.pick_torrent.side_effect = nothing
        await poller.tick()
        reasons = watchlist.misses()[MediaType.SHOW, SHOW_ID]
        assert reasons[1, 1].reason is MissReason.FEW_SHARERS

    async def test_a_pack_is_checked_against_the_first_day_of_its_season(
        self, poller: FollowPoller, torrent_client
    ):
        torrent_client.series_episodes.return_value = _listing(
            _episode(1, 1, 90), _episode(1, 2, 80)
        )
        await poller.tick()
        asked = torrent_client.pick_torrent.await_args_list[0].kwargs
        assert "episode" not in asked
        assert (asked["title"], asked["year"], asked["tmdb_id"]) == (TITLE, 2008, SHOW_ID)
        assert asked["aired"] == TODAY - timedelta(days=90)

    async def test_an_airing_season_never_asks_for_a_pack(
        self, poller: FollowPoller, torrent_client, watchlist: WatchlistStore
    ):
        await poller.tick()
        assert all("episode" in call.kwargs for call in torrent_client.pick_torrent.await_args_list)
        assert watchlist.season_states(SHOW_ID) == {}

    async def test_no_candidate_moves_on_to_the_next_episode(
        self, poller: FollowPoller, store: JobStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [None, None, _pick(2, 1)]
        await poller.tick()
        assert [(j.season, j.episode) for j in store.list_jobs()] == [(2, 1)]
        assert torrent_client.pick_torrent.await_count == 3

    async def test_caps_submissions_per_tick(
        self, poller: FollowPoller, store: JobStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), _pick(1, 2), _pick(2, 1)]
        await poller.tick()
        assert len(store.list_jobs()) == PER_TICK
        assert torrent_client.pick_torrent.await_count == PER_TICK

    async def test_marks_checked_and_last_submitted(
        self, poller: FollowPoller, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), None, _pick(2, 1)]
        await poller.tick()
        item = watchlist.get(MediaType.SHOW, SHOW_ID)
        assert item is not None and item.follow is not None
        assert item.follow.last_checked_at is not None
        assert item.follow.last_submitted == "S02E01"

    async def test_marks_checked_without_a_submission(
        self, poller: FollowPoller, watchlist: WatchlistStore
    ):
        await poller.tick()
        item = watchlist.get(MediaType.SHOW, SHOW_ID)
        assert item is not None and item.follow is not None
        assert item.follow.last_checked_at is not None
        assert item.follow.last_submitted is None

    async def test_skips_paused_follows(
        self, poller: FollowPoller, watchlist: WatchlistStore, torrent_client
    ):
        watchlist.set_paused(MediaType.SHOW, SHOW_ID, True)
        await poller.tick()
        torrent_client.series_episodes.assert_not_awaited()
        torrent_client.pick_torrent.assert_not_awaited()

    async def test_skips_saved_titles(
        self, poller: FollowPoller, watchlist: WatchlistStore, torrent_client
    ):
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        await poller.tick()
        torrent_client.series_episodes.assert_not_awaited()

    async def test_downloader_error_on_pick_stops_the_show_but_marks_checked(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), _downloader_down(), _pick(2, 1)]
        await poller.tick()
        assert [(j.season, j.episode) for j in store.list_jobs()] == [(1, 1)]
        item = watchlist.get(MediaType.SHOW, SHOW_ID)
        assert item is not None and item.follow is not None
        assert item.follow.last_checked_at is not None
        assert item.follow.last_submitted == "S01E01"

    async def test_one_show_raising_does_not_stop_the_sweep(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        watchlist.add(MediaType.SHOW, OTHER_SHOW_ID, WatchlistAddRequest(title="other"))
        watchlist.follow(OTHER_SHOW_ID, FollowRequest(start=FollowStart(mode="beginning")))
        torrent_client.series_episodes.side_effect = [
            RuntimeError("boom"),
            _listing(_episode(1, 1, 20)),
        ]
        torrent_client.pick_torrent.return_value = _pick(1, 1)
        await poller.tick()
        assert [j.tmdb_id for j in store.list_jobs()] == [SHOW_ID]

    async def test_a_submission_posts_nothing(self, poller: FollowPoller, torrent_client, mocker):
        """The message comes when the episode can be watched, not when it starts."""
        mocker.patch.object(follow_module.config, "discord_notify_webhook_url", WEBHOOK_URL)
        notice = mocker.patch("medialab_orchestrator.services.notify.post_discord", AsyncMock())
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), None, _pick(2, 1)]
        await poller.tick()
        notice.assert_not_awaited()


class TestChangedMeanwhile:
    """The user can switch to updates only while a search runs."""

    @pytest.fixture(params=["paused", "removed"])
    def change(self, request, watchlist: WatchlistStore):
        def act() -> None:
            if request.param == "paused":
                watchlist.set_paused(MediaType.SHOW, SHOW_ID, True)
            else:
                watchlist.remove(MediaType.SHOW, SHOW_ID)

        return act

    async def test_an_episode_found_too_late_is_not_downloaded(
        self, poller: FollowPoller, followed, watchlist: WatchlistStore, torrent_client, change
    ):
        async def pick(*_, season, episode, **__):
            change()
            return _pick(season, episode)

        torrent_client.pick_torrent.side_effect = pick
        await poller.tick()
        torrent_client.download.assert_not_awaited()
        assert torrent_client.pick_torrent.await_count == 1
        assert watchlist.submissions(SHOW_ID) == {}

    @pytest.mark.parametrize("is_found", [True, False])
    async def test_a_pack_found_too_late_is_not_downloaded(
        self,
        poller: FollowPoller,
        pack_followed,
        watchlist: WatchlistStore,
        torrent_client,
        change,
        is_found,
    ):
        async def pick(*_, season, **__):
            change()
            return _pack(season) if is_found else None

        torrent_client.pick_torrent.side_effect = pick
        await poller.tick()
        torrent_client.download.assert_not_awaited()
        assert torrent_client.pick_torrent.await_count == 1
        assert watchlist.submissions(SHOW_ID) == {}
        assert watchlist.season_states(SHOW_ID) == {}


async def _add(
    poller: FollowPoller, watchlist: WatchlistStore, start: FollowStart, **options
) -> None:
    watchlist.add(MediaType.SHOW, SHOW_ID, WatchlistAddRequest(title=TITLE))
    watchlist.follow(SHOW_ID, FollowRequest(start=start, **options))


class TestAdded:
    async def test_an_added_show_is_checked_without_waiting_for_a_tick(
        self, poller: FollowPoller, watchlist: WatchlistStore, mocker
    ) -> None:
        checked = asyncio.Event()

        async def check(item: WatchlistItem) -> list[str]:
            checked.set()
            return []

        mocker.patch.object(poller, "check_show", side_effect=check)
        running = asyncio.create_task(poller.run_added())
        await asyncio.sleep(0)
        await _add(poller, watchlist, FollowStart(mode=FollowStartMode.BEGINNING))
        poller.wake(SHOW_ID)
        await asyncio.wait_for(checked.wait(), timeout=1)
        running.cancel()

    @pytest.mark.parametrize("was_read_by_an_older_version", [False, True])
    async def test_a_show_that_was_never_read_is_checked_at_the_start(
        self,
        poller: FollowPoller,
        followed: WatchlistItem,
        watchlist: WatchlistStore,
        mocker,
        was_read_by_an_older_version: bool,
    ) -> None:
        if was_read_by_an_older_version:
            watchlist.set_looking_for(SHOW_ID, LookingFor(datetime.now(UTC), []))
        checked = asyncio.Event()
        mocker.patch.object(poller, "check_show", AsyncMock(side_effect=lambda _: checked.set()))
        running = asyncio.create_task(poller.run_added())
        await asyncio.wait_for(checked.wait(), timeout=1)
        running.cancel()

    async def test_a_failed_check_is_tried_again_soon(
        self, poller: FollowPoller, followed: WatchlistItem, mocker
    ) -> None:
        mocker.patch.object(follow_module, "RETRY_CHECK_SECONDS", 0)
        checked = asyncio.Event()

        async def check(_: WatchlistItem) -> list[str]:
            if poller.check_show.await_count > 1:
                checked.set()
                return []
            raise RuntimeError("down")

        mocker.patch.object(poller, "check_show", AsyncMock(side_effect=check))
        running = asyncio.create_task(poller.run_added())
        await asyncio.wait_for(checked.wait(), timeout=1)
        running.cancel()

    async def test_one_retry_waits_at_a_time_also_after_a_tick(
        self, poller: FollowPoller, followed: WatchlistItem, mocker
    ) -> None:
        mocker.patch.object(poller, "check_show", AsyncMock(side_effect=RuntimeError("down")))
        await poller.tick()
        first = poller._retries[SHOW_ID]
        await poller.tick()
        assert first.cancelled() and not poller._retries[SHOW_ID].cancelled()
        poller._retries[SHOW_ID].cancel()

    async def test_two_checks_of_one_show_fetch_an_episode_once(
        self, poller: FollowPoller, followed: WatchlistItem, torrent_client, store: JobStore, mocker
    ) -> None:
        mocker.patch.object(follow_module.config, "follow_max_submissions_per_tick", 3)
        torrent_client.pick_torrent = AsyncMock(
            side_effect=lambda query, *, season, episode, **_: _pick(season, episode)
        )
        checks = (poller.check_show(followed), poller.check_show(followed))
        assert await asyncio.gather(*checks) == [["S01E01", "S01E02", "S02E01"], []]

    @pytest.mark.parametrize(
        ("last_days_ago", "listing", "stays"),
        [
            (20, {}, False),
            (FAR_AHEAD, {}, True),
            (None, {}, True),
            (None, {"status": "Ended"}, False),
            (20, {"seasons": [Season(season=1, episode_count=10)]}, True),
            (20, {"next_episode": Episode(season=1, episode=3)}, True),
        ],
        ids=["all out", "to come", "no date", "no date, ended", "more counted", "more announced"],
    )
    async def test_chosen_seasons_end_the_follow_once_they_are_there(
        self, poller, watchlist, torrent_client, followed, last_days_ago, listing, stays
    ) -> None:
        episodes = [_episode(1, 1, 30), _episode(1, 2, last_days_ago)]
        torrent_client.series_episodes.return_value = _listing(*episodes).model_copy(update=listing)
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        start = FollowStart(mode=FollowStartMode.SEASONS, seasons=[1])
        await _add(poller, watchlist, start, new_episodes=False)
        for n in (1, 2):
            watchlist.record_submission(SHOW_ID, 1, n, "job")
        if stays:
            watchlist.clear_submission(SHOW_ID, 1, 2)
        await poller.check_show(watchlist.get(MediaType.SHOW, SHOW_ID))
        assert (watchlist.get(MediaType.SHOW, SHOW_ID) is not None) is stays

    async def test_the_follow_stays_until_its_download_is_in_the_library(
        self, poller, watchlist, store: JobStore, torrent_client, followed
    ) -> None:
        torrent_client.series_episodes.return_value = _listing(
            _episode(1, 1, 30), _episode(1, 2, 20)
        )
        torrent_client.pick_torrent = AsyncMock(return_value=_pick(1, 1))
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        start = FollowStart(mode=FollowStartMode.SEASONS, seasons=[1])
        await _add(poller, watchlist, start, new_episodes=False, numbering=NumberingMode.TMDB)
        assert await poller.check_show(watchlist.get(MediaType.SHOW, SHOW_ID)) == ["S01"]
        [job] = store.list_jobs()
        for status, stays in (
            (JobStatus.DOWNLOADING, True),
            (JobStatus.NEEDS_ATTENTION, True),
            (JobStatus.DONE, False),
        ):
            store.update_job(job.id, status=status)
            item = watchlist.get(MediaType.SHOW, SHOW_ID)
            assert item is not None
            assert await poller.check_show(item) == []
            assert (watchlist.get(MediaType.SHOW, SHOW_ID) is not None) is stays

    @pytest.mark.parametrize("episodes", [[], [_episode(1, 1, FAR_AHEAD)]], ids=["none", "unaired"])
    async def test_a_show_with_nothing_out_yet_stays(
        self, poller, watchlist, torrent_client, followed, episodes
    ) -> None:
        torrent_client.series_episodes.return_value = _listing(*episodes)
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        start = FollowStart(mode=FollowStartMode.BEGINNING)
        await _add(poller, watchlist, start, new_episodes=False)
        await poller.check_show(watchlist.get(MediaType.SHOW, SHOW_ID))
        assert watchlist.get(MediaType.SHOW, SHOW_ID) is not None

    def test_a_show_chosen_before_it_airs_is_fetched_and_then_done(self) -> None:
        """Without new episodes, but nothing was out when it was chosen."""
        follow = _follow(FollowStartMode.BEGINNING, followed_days_ago=60).model_copy(
            update={"new_episodes": False}
        )
        aired = _browse(_episode(1, 1, 30), _episode(1, 2, 20))
        wanted = wanted_episodes(aired, follow, {}, now=NOW, delay_hours=0)
        assert [episode.episode for episode in wanted] == [1, 2]
        there = [_episode(1, n, 30).model_copy(update={"in_library": True}) for n in (1, 2)]
        assert is_complete(_browse(*there), follow, {}, set())
        assert not is_complete(_browse(there[0], _episode(1, 2, FAR_AHEAD)), follow, {}, set())

    @pytest.mark.parametrize(
        "status", [JobStatus.DONE, JobStatus.DISMISSED, JobStatus.NEEDS_ATTENTION]
    )
    async def test_what_is_gone_is_fetched_when_the_show_is_added_again(
        self, poller, watchlist, store: JobStore, torrent_client, followed, status
    ) -> None:
        torrent_client.series_episodes.return_value = _listing(_episode(1, 1, 30))
        torrent_client.pick_torrent = AsyncMock(return_value=_pick(1, 1))
        torrent_client.download = AsyncMock(return_value={"torrent_hash": GONE_HASH})
        await poller.check_show(followed)
        store.update_job(store.list_jobs()[0].id, status=status)
        assert await poller.check_show(followed) == []
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        start = FollowStart(mode=FollowStartMode.SEASONS, seasons=[1])
        await _add(poller, watchlist, start, new_episodes=False)
        assert await poller.check_show(watchlist.get(MediaType.SHOW, SHOW_ID)) == ["S01"]
        newest, earlier = store.list_jobs()
        # The same release: the new job has its torrent.
        assert (newest.status, newest.torrent_hash) == (JobStatus.DOWNLOAD_SUBMITTED, GONE_HASH)
        assert earlier.torrent_hash is None and earlier.status in (
            JobStatus.DONE,
            JobStatus.DISMISSED,
        )

    async def test_a_release_whose_files_are_there_keeps_its_job(
        self, poller, watchlist, store: JobStore, torrent_client, followed, tmp_path
    ) -> None:
        placed = tmp_path / "episode.mkv"
        placed.touch()
        torrent_client.series_episodes.return_value = _listing(_episode(1, 1, 30))
        torrent_client.pick_torrent = AsyncMock(return_value=_pick(1, 1))
        torrent_client.download = AsyncMock(return_value={"torrent_hash": GONE_HASH})
        await poller.check_show(followed)
        first = store.list_jobs()[0]
        store.update_job(first.id, status=JobStatus.DONE, placed_paths=[str(placed)])
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        await _add(poller, watchlist, FollowStart(mode=FollowStartMode.SEASONS, seasons=[1]))
        await poller.check_show(watchlist.get(MediaType.SHOW, SHOW_ID))
        assert store.get_job_by_id(first.id).torrent_hash == GONE_HASH

    async def test_a_running_download_keeps_its_record_when_added_again(
        self, watchlist: WatchlistStore, followed
    ) -> None:
        watchlist.record_submission(SHOW_ID, 1, 1, "running")
        watchlist.record_submission(SHOW_ID, 1, 2, "done")
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        watchlist.add(MediaType.SHOW, SHOW_ID, WatchlistAddRequest(title=TITLE))
        request = FollowRequest(start=FollowStart(mode=FollowStartMode.BEGINNING))
        watchlist.follow(SHOW_ID, request, running_jobs={"running"})
        assert set(watchlist.submissions(SHOW_ID)) == {(1, 1)}

    async def test_another_season_brings_no_deleted_episode_back(
        self, watchlist: WatchlistStore, poller
    ) -> None:
        await _add(poller, watchlist, FollowStart(mode=FollowStartMode.SEASONS, seasons=[1]))
        watchlist.ignore_episodes(SHOW_ID, [(1, 1), (2, 1)])
        both = FollowStart(mode=FollowStartMode.SEASONS, seasons=[1, 2])
        watchlist.follow(SHOW_ID, FollowRequest(start=both))
        assert set(watchlist.submissions(SHOW_ID)) == {(1, 1)}

    async def test_nothing_is_fetched_while_the_library_cannot_be_read(
        self, poller, followed, jellyfin_client, torrent_client
    ) -> None:
        jellyfin_client.library_episodes.side_effect = _downloader_down()
        with pytest.raises(AppException):
            await poller.check_show(followed)
        torrent_client.pick_torrent.assert_not_awaited()

    async def test_what_was_deleted_is_wanted_again_when_chosen_by_name(
        self, watchlist: WatchlistStore, poller
    ) -> None:
        await _add(poller, watchlist, FollowStart(mode=FollowStartMode.NEW_ONLY))
        watchlist.ignore_episodes(SHOW_ID, [(1, 1), (2, 1)])
        chosen = FollowRequest(start=FollowStart(mode=FollowStartMode.SEASONS, seasons=[2]))
        watchlist.follow(SHOW_ID, chosen)
        assert set(watchlist.submissions(SHOW_ID)) == {(1, 1)}
        watchlist.ignore_episodes(SHOW_ID, [(2, 1)])
        watchlist.follow(SHOW_ID, chosen.model_copy(update={"resolution": "4K"}))
        assert (2, 1) in watchlist.submissions(SHOW_ID)


class TestRunLoop:
    async def test_run_rereads_the_interval_each_sleep(self, poller: FollowPoller, mocker) -> None:
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 1:
                mocker.patch.object(follow_module.config, "follow_poll_interval_seconds", 0)
            elif len(sleeps) == 2:
                mocker.patch.object(follow_module.config, "follow_poll_interval_seconds", 90)
            else:
                raise RuntimeError("stop")

        mocker.patch.object(follow_module.config, "follow_poll_interval_seconds", 300)
        mocker.patch.object(follow_module.asyncio, "sleep", fake_sleep)
        tick = mocker.patch.object(poller, "tick", AsyncMock())
        with pytest.raises(RuntimeError):
            await poller.run()
        assert sleeps == [300.0, follow_module.PAUSED_POLL_RECHECK_SECONDS, 90.0]
        assert tick.await_count == 1


class TestNotify:
    @pytest.fixture
    def http(self, mocker) -> MagicMock:
        client = MagicMock()
        client.post = AsyncMock(return_value=MagicMock(raise_for_status=MagicMock()))
        factory = mocker.patch.object(notify.httpx, "AsyncClient")
        factory.return_value.__aenter__ = AsyncMock(return_value=client)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        return client

    async def test_posts_the_content_as_json(self, http: MagicMock):
        await notify.post_discord(WEBHOOK_URL, "hello")
        http.post.assert_awaited_once_with(WEBHOOK_URL, json={"content": "hello"})

    async def test_never_raises(self, http: MagicMock):
        http.post.side_effect = httpx.ConnectError("refused")
        await notify.post_discord(WEBHOOK_URL, "hello")


def _pack(season: int) -> dict:
    return {
        "fileName": f"Show.S{season:02d}.COMPLETE.720p",
        "fileUrl": f"magnet:?xt=urn:btih:pack{season}",
        "nbSeeders": 40,
    }


def _pick_calls(torrent_client) -> list[tuple]:
    """(season, episode, min_seeders, timeout_seconds) per pick call."""
    return [
        (
            c.kwargs["season"],
            c.kwargs.get("episode"),
            c.kwargs["min_seeders"],
            c.kwargs.get("timeout_seconds"),
        )
        for c in torrent_client.pick_torrent.await_args_list
    ]


@pytest.fixture
def pack_followed(followed, watchlist: WatchlistStore, torrent_client) -> WatchlistItem:
    """Season 1 complete (two aired episodes), season 2 airing (one aired, one
    not), followed from S01E02 so the start season is still pack-eligible."""
    torrent_client.series_episodes.return_value = _listing(
        _episode(1, 1, 20), _episode(1, 2, 10), _episode(2, 1, 5), _episode(2, 2, None)
    )
    return watchlist.follow(
        SHOW_ID,
        FollowRequest(
            start=FollowStart(mode=FollowStartMode.FROM, season=1, episode=2),
            resolution=RESOLUTION,
        ),
    )


class TestPackEligibility:
    def test_complete_untouched_season_is_eligible(self):
        browse = _browse(_episode(1, 1, 20), _episode(1, 2, 10), _episode(2, 1, 5))
        assert pack_eligible(browse, 1, {}, now=NOW, delay_hours=DELAY_HOURS)

    def test_airing_or_undated_season_is_not(self):
        browse = _browse(_episode(1, 1, 20), _episode(1, 2, None))
        assert not pack_eligible(browse, 1, {}, now=NOW, delay_hours=DELAY_HOURS)
        fresh = _browse(_episode(1, 1, 20), _episode(1, 2, 0))
        assert not pack_eligible(fresh, 1, {}, now=NOW, delay_hours=DELAY_HOURS)

    def test_anything_fetched_queued_or_submitted_disqualifies(self):
        in_library = _browse(_episode(1, 1, 20, in_library=True), _episode(1, 2, 10))
        assert not pack_eligible(in_library, 1, {}, now=NOW, delay_hours=DELAY_HOURS)
        queued = _browse(_episode(1, 1, 20, queued_job_id="j"), _episode(1, 2, 10))
        assert not pack_eligible(queued, 1, {}, now=NOW, delay_hours=DELAY_HOURS)
        clean = _browse(_episode(1, 1, 20), _episode(1, 2, 10))
        submissions = {(1, 1): (SubmissionState.IGNORED, None)}
        assert not pack_eligible(clean, 1, submissions, now=NOW, delay_hours=DELAY_HOURS)

    def test_a_season_tmdb_still_expects_more_of_is_not(self):
        upcoming = Episode(season=1, episode=3, air_date=TODAY + timedelta(days=7))
        browse = _browse(_episode(1, 1, 20), _episode(1, 2, 10)).model_copy(
            update={"next_episode": upcoming}
        )
        assert not pack_eligible(browse, 1, {}, now=NOW, delay_hours=DELAY_HOURS)
        short = _browse(_episode(1, 1, 20), _episode(1, 2, 10)).model_copy(
            update={"seasons": [Season(season=1, episode_count=10)]}
        )
        assert not pack_eligible(short, 1, {}, now=NOW, delay_hours=DELAY_HOURS)
        counted = short.model_copy(update={"seasons": [Season(season=1, episode_count=2)]})
        assert pack_eligible(counted, 1, {}, now=NOW, delay_hours=DELAY_HOURS)

    def test_specials_and_empty_seasons_are_not(self):
        browse = _browse(_episode(0, 1, 20), _episode(1, 1, 20))
        assert not pack_eligible(browse, 0, {}, now=NOW, delay_hours=DELAY_HOURS)
        assert not pack_eligible(browse, 5, {}, now=NOW, delay_hours=DELAY_HOURS)

    def test_season_code(self):
        assert season_code(3) == "S03"


@pytest.mark.usefixtures("pack_followed")
class TestPacks:
    async def test_complete_season_is_fetched_as_one_pack_and_the_airing_one_per_episode(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pack(1), _pick(2, 1)]
        submitted = await poller.check_show(watchlist.get(MediaType.SHOW, SHOW_ID))
        assert submitted == ["S01", "S02E01"]
        jobs = sorted(store.list_jobs(), key=lambda j: (j.season, j.episode or 0))
        assert [(j.season, j.episode) for j in jobs] == [(1, None), (2, 1)]
        assert jobs[0].release_name == "Show.S01.COMPLETE.720p"
        assert watchlist.submissions(SHOW_ID) == {
            (1, 1): (SubmissionState.SUBMITTED, jobs[0].id),
            (1, 2): (SubmissionState.SUBMITTED, jobs[0].id),
            (2, 1): (SubmissionState.SUBMITTED, jobs[1].id),
        }
        state = watchlist.season_state(SHOW_ID, 1)
        assert state is not None
        assert (state.mode, state.attempts, state.job_id) == (SeasonFollowMode.PACK, 1, jobs[0].id)
        assert _pick_calls(torrent_client) == [
            (1, None, PACK_SEEDERS, PACK_TIMEOUT),
            (2, 1, MIN_SEEDERS, None),
        ]
        item = watchlist.get(MediaType.SHOW, SHOW_ID)
        assert item is not None and item.follow is not None
        assert item.follow.last_submitted == "S02E01"

    async def test_a_missing_pack_goes_by_episode_in_the_same_check(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [None, None, _pick(1, 2), _pick(2, 1)]
        await poller.tick()
        assert _pick_calls(torrent_client) == [
            (1, None, PACK_SEEDERS, PACK_TIMEOUT),
            (1, None, RETRY_SEEDERS, RETRY_TIMEOUT),
            (1, 2, RETRY_SEEDERS, None),
            (2, 1, MIN_SEEDERS, None),
        ]
        assert {(j.season, j.episode) for j in store.list_jobs()} == {(1, 2), (2, 1)}
        state = watchlist.season_state(SHOW_ID, 1)
        assert state is not None and state.mode is SeasonFollowMode.EPISODES
        assert watchlist.looking_for()[SHOW_ID].episodes == []

    async def test_a_pack_with_other_episodes_is_not_fetched_again(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_pack(1), None]
        await poller.tick()
        [pack] = store.list_jobs()
        placed = [f"/media/Shows/Show/Show S01E{n} - 720p.mkv" for n in (13, 14)]
        store.update_job(pack.id, status=JobStatus.DONE, placed_paths=placed)
        torrent_client.pick_torrent.reset_mock()
        torrent_client.pick_torrent.side_effect = None
        await poller.tick()
        assert all(call[1] is not None for call in _pick_calls(torrent_client))
        assert (1, 2) in [call[:2] for call in _pick_calls(torrent_client)]

    async def test_a_missing_pack_is_looked_for_again_after_a_week(
        self, poller: FollowPoller, torrent_client, mocker
    ):
        torrent_client.pick_torrent.return_value = None
        await poller.tick()
        torrent_client.pick_torrent.reset_mock()
        await poller.tick()
        assert all(call[1] is not None for call in _pick_calls(torrent_client))
        mocker.patch.object(follow_module, "PACK_AGAIN_AFTER", timedelta(0))
        torrent_client.pick_torrent.reset_mock()
        await poller.tick()
        assert (1, None) in [call[:2] for call in _pick_calls(torrent_client)]

    async def test_a_rarer_pack_is_taken_on_the_second_look(
        self, poller: FollowPoller, store: JobStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [None, _pack(1), None]
        await poller.tick()
        assert [(j.season, j.episode) for j in store.list_jobs()] == [(1, None)]

    @pytest.mark.parametrize(
        ("placed", "left"),
        [
            (["Show S01E01 - 720p.mkv"], [(1, 2)]),
            (["Show S01E01-E02 - 720p.mkv"], []),
            (["Show S01E01 - 720p.mkv", "Show S01E02 - 720p.mkv"], []),
            (["S09E09 Show S01E01.mkv"], [(1, 2)]),
            (["Extra.mkv"], []),
        ],
    )
    async def test_what_a_pack_lacks_is_looked_for_by_episode(
        self, poller, store: JobStore, watchlist: WatchlistStore, torrent_client, placed, left
    ):
        torrent_client.pick_torrent.side_effect = [_pack(1), None]
        await poller.tick()
        [pack] = store.list_jobs()
        torrent_client.pick_torrent.reset_mock()
        torrent_client.pick_torrent.side_effect = None
        await poller.tick()
        # Nothing is known while it downloads.
        assert [c[:2] for c in _pick_calls(torrent_client)] == [(2, 1)]
        store.update_job(
            pack.id, status=JobStatus.DONE, placed_paths=[f"/media/Shows/Show/{p}" for p in placed]
        )
        torrent_client.pick_torrent.reset_mock()
        await poller.tick()
        assert [c[:2] for c in _pick_calls(torrent_client)] == [*left, (2, 1)]

    async def test_episodes_mode_takes_the_episode_path(
        self, poller: FollowPoller, watchlist: WatchlistStore, torrent_client
    ):
        watchlist.set_season_mode(SHOW_ID, 1, SeasonFollowMode.EPISODES, tried=True)
        await poller.tick()
        # The follow starts at S01E02, so that is the first episode asked for alone.
        assert _pick_calls(torrent_client)[:2] == [
            (1, 2, RETRY_SEEDERS, None),
            (2, 1, MIN_SEEDERS, None),
        ]

    async def test_an_episode_already_in_the_library_sends_the_rest_one_by_one(
        self, poller: FollowPoller, torrent_client, jellyfin_client
    ):
        jellyfin_client.library_episodes.return_value = LibraryEpisodesResponse(
            tmdb_id=SHOW_ID, episodes=[{"season": 1, "episode": 1}]
        )
        await poller.tick()
        assert _pick_calls(torrent_client)[0] == (1, 2, MIN_SEEDERS, None)

    async def test_a_pack_counts_once_against_the_tick_cap(
        self, poller: FollowPoller, store: JobStore, torrent_client, mocker
    ):
        mocker.patch.object(follow_module.config, "follow_max_submissions_per_tick", 1)
        torrent_client.pick_torrent.side_effect = [_pack(1), _pick(2, 1)]
        await poller.tick()
        assert [(j.season, j.episode) for j in store.list_jobs()] == [(1, None)]
        assert torrent_client.pick_torrent.await_count == 1

    async def test_downloader_error_on_the_pack_stops_the_show_for_the_tick(
        self, poller: FollowPoller, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [_downloader_down(), _pick(2, 1)]
        await poller.tick()
        assert store.list_jobs() == []
        assert watchlist.season_states(SHOW_ID) == {}


@pytest.mark.usefixtures("followed")
class TestSpots:
    """Two downloads of a show at once, and three episodes to get."""

    @pytest.fixture(autouse=True)
    def found(self, torrent_client):
        torrent_client.pick_torrent.side_effect = lambda query, *, season, episode, **_: _pick(
            season, episode
        )

    @pytest.fixture
    def clock(self, mocker):
        return mocker.patch.object(follow_module, "monotonic", return_value=1000.0)

    @staticmethod
    def _transfers(torrent_client, store: JobStore, *, is_connected=True, **first) -> None:
        """The first download as told, and the others downloading."""
        going = {"state": "downloading", "progress": 0.5, "idle_seconds": 0}
        jobs = sorted(store.list_jobs(), key=lambda j: (j.season, j.episode))
        torrent_client.transfers.return_value = {
            "data": [
                going | {"hash": job.torrent_hash} | (first if job is jobs[0] else {})
                for job in jobs
            ],
            "is_connected": is_connected,
        }

    @staticmethod
    def _codes(store: JobStore) -> list[tuple]:
        return sorted((j.season, j.episode) for j in store.list_jobs())

    @pytest.fixture
    def watched(self, poller, mocker):
        """Minutes that medialab looks on, once a minute."""
        now = mocker.patch.object(spots, "monotonic", return_value=0.0)

        async def look_on(minutes: int) -> None:
            for _ in range(minutes):
                await poller.fill_spots()
                now.return_value += 60

        look_on.now = now
        return look_on

    @pytest.mark.parametrize(
        ("first", "is_connected", "goes_on"),
        [
            ({}, True, False),
            ({"idle_seconds": 3599}, True, False),
            ({"idle_seconds": 3600}, True, True),
            ({"idle_seconds": None}, True, False),
            ({"idle_seconds": 3600}, False, False),
            ({"idle_seconds": 3600, "state": "queuedDL"}, True, False),
            ({"state": "stoppedDL"}, True, True),
            ({"progress": 1.0, "state": "stalledUP"}, True, True),
        ],
        ids=["going", "short", "stalled", "untold", "offline", "queued", "paused", "complete"],
    )
    async def test_the_next_starts_when_a_spot_is_free(
        self, poller, store, torrent_client, watched, first, is_connected, goes_on
    ):
        await poller.tick()
        assert self._codes(store) == [(1, 1), (1, 2)]
        self._transfers(torrent_client, store, is_connected=is_connected, **first)
        await watched(12)
        assert ((2, 1) in self._codes(store)) is goes_on

    @pytest.mark.parametrize(
        "status",
        [JobStatus.DONE, JobStatus.NEEDS_ATTENTION, JobStatus.DELETED, JobStatus.RENAME],
    )
    async def test_what_ended_takes_no_spot(self, poller, store, torrent_client, status):
        await poller.tick()
        self._transfers(torrent_client, store)
        store.update_job(store.list_jobs()[0].id, status=status)
        await poller.fill_spots()
        assert (2, 1) in self._codes(store)

    async def test_after_a_night_asleep_downloads_get_time_to_go_on(
        self, poller, store, torrent_client, watched
    ):
        await poller.tick()
        self._transfers(torrent_client, store)
        await watched(1)
        watched.now.return_value += 8 * 3600
        self._transfers(torrent_client, store, idle_seconds=8 * 3600)
        await watched(9)
        self._transfers(torrent_client, store)
        await watched(1)
        self._transfers(torrent_client, store, idle_seconds=3600)
        await watched(9)
        assert self._codes(store) == [(1, 1), (1, 2)]

    async def test_one_that_comes_back_stops_nothing(self, poller, store, torrent_client, watched):
        await poller.tick()
        self._transfers(torrent_client, store, idle_seconds=3600)
        await watched(12)
        self._transfers(torrent_client, store)
        await watched(2)
        assert len(self._codes(store)) == 3
        torrent_client.remove_transfer.assert_not_awaited()

    async def test_one_is_tried_when_no_tracker_answers_any_more(
        self, poller, store, torrent_client
    ):
        await poller.tick()
        self._transfers(torrent_client, store, is_connected=False)
        for transfer in torrent_client.transfers.return_value["data"]:
            transfer["idle_seconds"] = 90 * 3600
        await poller.fill_spots()
        assert len(self._codes(store)) == 2
        await poller.tick()
        assert len(self._codes(store)) == 3

    async def test_one_that_is_gone_for_long_takes_no_spot(
        self, poller, store, torrent_client, mocker
    ):
        await poller.tick()
        torrent_client.transfers.return_value = {"data": [], "is_connected": True}
        await poller.fill_spots()
        assert len(self._codes(store)) == 2
        mocker.patch.object(spots.config, "unsubmitted_grace_seconds", 0)
        await poller.fill_spots()
        assert len(self._codes(store)) == 3

    async def test_a_refused_download_is_not_tried_again_before_the_regular_check(
        self, poller, store, torrent_client, clock
    ):
        torrent_client.download.side_effect = _downloader_down()
        await poller.tick()
        for _ in range(3):
            clock.return_value += follow_module.RETRY_CHECK_SECONDS
            await poller.fill_spots()
        assert len(store.list_jobs()) == 1

    async def test_a_known_dead_release_under_another_name_stops_the_show_only_shortly(
        self, poller, store, torrent_client, clock
    ):
        same = hashlib.sha1(b"magnet:?xt=urn:btih:11").hexdigest()
        dead = store.create_job(
            torrent_hash=same,
            release_name="Dead.S01E01",
            media_type=MediaType.SHOW,
            tmdb_id=SHOW_ID,
            season=1,
            episode=1,
        )
        store.update_job(dead.id, status=JobStatus.DELETED, verdict=Verdict.DEAD)
        await poller.tick()
        assert (1, 2) not in self._codes(store)
        torrent_client.pick_torrent.side_effect = lambda query, *, season, episode, **_: (
            None if episode == 1 and season == 1 else _pick(season, episode)
        )
        clock.return_value += follow_module.RETRY_CHECK_SECONDS
        await poller.fill_spots()
        assert {(1, 2), (2, 1)} <= set(self._codes(store))

    async def test_the_whole_series_is_looked_for_once_between_regular_checks(
        self, poller, torrent_client, clock
    ):
        torrent_client.series_episodes.return_value = SeriesEpisodesResponse(
            tmdb_id=SHOW_ID,
            status="Ended",
            seasons=[Season(season=1), Season(season=2)],
            episodes=[
                Episode(season=season, episode=1, air_date=TODAY - timedelta(days=90 - season))
                for season in (1, 2)
            ],
        )

        async def slow(*_, **__):
            clock.return_value += follow_module.LOOK_SECONDS_PER_CHECK

        torrent_client.pick_torrent.side_effect = slow
        await poller.tick()
        await poller.fill_spots()
        calls = torrent_client.pick_torrent.await_args_list
        assert sum("season" not in call.kwargs for call in calls) == 1

    async def test_shows_take_turns(self, poller, torrent_client, store, clock, watched):
        await poller.tick()
        for job in store.list_jobs():
            store.update_job(job.id, status=JobStatus.DONE)
        torrent_client.series_episodes.return_value = _listing(
            *(_episode(1, n, 40 - n) for n in range(1, 8)), _episode(1, 9, None)
        )

        async def in_vain(*_, **__):
            clock.return_value += follow_module.LOOK_SECONDS_PER_TURN

        torrent_client.pick_torrent.side_effect = in_vain
        torrent_client.pick_torrent.reset_mock()
        await poller.fill_spots()
        assert torrent_client.pick_torrent.await_count == 1

    async def test_the_loop_waits_while_paused_and_survives_an_error(self, poller, mocker):
        mocker.patch.object(follow_module, "SPOTS_CHECK_SECONDS", 0)
        mocker.patch.object(follow_module.config, "follow_poll_interval_seconds", 0)
        fill = mocker.patch.object(poller, "fill_spots", AsyncMock(side_effect=_downloader_down()))
        loop = asyncio.create_task(poller.run_spots())
        for _ in range(5):
            await asyncio.sleep(0)
        fill.assert_not_awaited()
        mocker.patch.object(follow_module.config, "follow_poll_interval_seconds", 60)
        for _ in range(10):
            await asyncio.sleep(0)
        loop.cancel()
        assert fill.await_count > 1

    async def test_a_pack_takes_one_spot(self, poller, store, torrent_client):
        torrent_client.series_episodes.return_value = _listing(
            *(_episode(1, n, 40 - n) for n in range(1, 5)),
            *(_episode(2, n, 20 - n) for n in range(1, 4)),
            next_episode=Episode(season=2, episode=4, air_date=TODAY + timedelta(days=7)),
        )
        torrent_client.pick_torrent.side_effect = lambda query, *, season, episode=None, **_: (
            _pack(season) if episode is None else _pick(season, episode)
        )
        await poller.tick()
        assert {(j.season, j.episode) for j in store.list_jobs()} == {(1, None), (2, 1)}

    async def test_a_regular_check_adds_no_more_than_there_are_spots(
        self, poller, store, torrent_client
    ):
        await poller.tick()
        self._transfers(torrent_client, store)
        await poller.tick()
        assert self._codes(store) == [(1, 1), (1, 2)]
        torrent_client.transfers.side_effect = _downloader_down()
        await poller.tick()
        assert self._codes(store) == [(1, 1), (1, 2)]

    async def test_nothing_is_looked_for_twice_between_regular_checks(self, poller, torrent_client):
        torrent_client.pick_torrent.side_effect = None
        await poller.tick()
        torrent_client.pick_torrent.reset_mock()
        torrent_client.transfers.reset_mock()
        await poller.fill_spots()
        torrent_client.pick_torrent.assert_not_awaited()
        torrent_client.transfers.assert_not_awaited()
        await poller.tick()
        assert torrent_client.pick_torrent.await_count == 3

    async def test_after_a_start_free_spots_are_filled(
        self, poller, store, watchlist, torrent_client, jellyfin_client
    ):
        await poller.tick()
        self._transfers(torrent_client, store, state="stoppedDL")
        restarted = FollowPoller(
            store=store,
            watchlist=watchlist,
            torrent_client=torrent_client,
            jellyfin_client=jellyfin_client,
        )
        await restarted.fill_spots()
        assert (2, 1) in self._codes(store)

    async def test_an_error_rests_the_show_for_a_while(self, poller, store, torrent_client, clock):
        picks = torrent_client.pick_torrent
        works, picks.side_effect = picks.side_effect, _downloader_down()
        await poller.tick()
        picks.side_effect = works
        await poller.fill_spots()
        assert store.list_jobs() == []
        clock.return_value += follow_module.RETRY_CHECK_SECONDS
        await poller.fill_spots()
        assert self._codes(store) == [(1, 1), (1, 2)]

    async def test_over_the_limit_waits_for_the_regular_check(
        self, poller, store, torrent_client, clock, mocker
    ):
        kept = mocker.patch.object(poller.limits, "is_rest_kept", AsyncMock(return_value=False))
        await poller.tick()
        clock.return_value += 5 * follow_module.RETRY_CHECK_SECONDS
        kept.return_value = True
        await poller.fill_spots()
        assert store.list_jobs() == []
        await poller.tick()
        assert self._codes(store) == [(1, 1), (1, 2)]

    async def test_a_show_that_is_being_checked_is_left_alone(self, poller, torrent_client, store):
        await poller.tick()
        self._transfers(torrent_client, store, state="stoppedDL")
        async with poller._checking[SHOW_ID]:
            await asyncio.wait_for(poller.fill_spots(), timeout=1)
        assert (2, 1) not in self._codes(store)

    async def test_a_show_for_news_only_gets_nothing(
        self, poller, watchlist, torrent_client, store
    ):
        await poller.tick()
        self._transfers(torrent_client, store, state="stoppedDL")
        watchlist.set_paused(MediaType.SHOW, SHOW_ID, True)
        await poller.fill_spots()
        assert (2, 1) not in self._codes(store)


class TestPickClient:
    async def test_pick_sends_the_scope_and_treats_404_as_no_candidate(self, mocker):
        request = mocker.patch.object(TorrentDownloaderClient, "request", AsyncMock())
        request.return_value = None
        mocker.patch.object(torrent_downloader.config, "torrent_downloader_url", "http://td")
        client = TorrentDownloaderClient()
        assert (
            await client.pick_torrent(
                TITLE, season=2, episode=5, resolution=RESOLUTION, min_seeders=MIN_SEEDERS
            )
            is None
        )
        request.assert_awaited_once_with(
            "GET",
            "/api/v1/search/torrents/pick",
            params={
                "query": TITLE,
                "media_type": "show",
                "season": 2,
                "episode": 5,
                "resolution": RESOLUTION,
                "quality": "home",
                "min_seeders": MIN_SEEDERS,
            },
            accept=(404,),
            on_accepted=ANY,
            wait_seconds=300.0,
        )

    @pytest.mark.parametrize(
        ("body", "told"),
        [
            ({"reason": "few_sharers"}, [MissReason.FEW_SHARERS]),
            ({}, []),  # a downloader from before the reasons
            ({"reason": "moon_phase"}, []),
        ],
    )
    async def test_it_passes_on_why_there_is_no_copy(self, mocker, body, told):
        mocker.patch.object(torrent_downloader.config, "torrent_downloader_url", "http://td")
        client = TorrentDownloaderClient()
        answer = {"status": "error", "code": "NO_CANDIDATE", "detail": "None.", **body}
        client._transport = httpx.MockTransport(lambda _: httpx.Response(404, json=answer))
        reasons: list[MissReason] = []
        picked = await client.pick_torrent(
            TITLE, season=2, episode=5, resolution=RESOLUTION, on_miss=reasons.append
        )
        assert (picked, reasons) == (None, told)

    async def test_season_pick_omits_the_episode_and_carries_the_timeout(self, mocker):
        request = mocker.patch.object(TorrentDownloaderClient, "request", AsyncMock())
        request.return_value = _pack(2)
        mocker.patch.object(torrent_downloader.config, "torrent_downloader_url", "http://td")
        await TorrentDownloaderClient().pick_torrent(
            TITLE, season=2, resolution=RESOLUTION, min_seeders=PACK_SEEDERS, timeout_seconds=90
        )
        assert request.await_args.kwargs["params"] == {
            "query": TITLE,
            "media_type": "show",
            "season": 2,
            "resolution": RESOLUTION,
            "quality": "home",
            "min_seeders": PACK_SEEDERS,
            "timeout_seconds": 90,
        }

    async def test_pick_returns_the_result_body(self, mocker):
        request = mocker.patch.object(TorrentDownloaderClient, "request", AsyncMock())
        request.return_value = _pick(2, 5)
        mocker.patch.object(torrent_downloader.config, "torrent_downloader_url", "http://td")
        result = await TorrentDownloaderClient().pick_torrent(
            TITLE, season=2, episode=5, resolution=RESOLUTION, min_seeders=MIN_SEEDERS
        )
        assert result == _pick(2, 5)


EPISODES_URL = f"/api/v1/watchlist/show/{SHOW_ID}/episodes"
CHECK_URL = f"/api/v1/watchlist/show/{SHOW_ID}/follow/check"


@pytest.mark.usefixtures("followed")
class TestSeasonRoutes:
    def test_episodes_carry_the_season_states(self, app_client, watchlist: WatchlistStore):
        assert app_client.get(EPISODES_URL).json()["seasons_follow"] == []
        watchlist.set_season_mode(SHOW_ID, 1, SeasonFollowMode.EPISODES, tried=True)
        states = app_client.get(EPISODES_URL).json()["seasons_follow"]
        assert [(s["season"], s["mode"], s["attempts"]) for s in states] == [(1, "episodes", 1)]


@pytest.mark.usefixtures("followed")
class TestRoutes:
    def test_episodes_carry_submitted_and_wanted(self, app_client, watchlist: WatchlistStore):
        watchlist.record_submission(SHOW_ID, 1, 1, "job-1")
        resp = app_client.get(EPISODES_URL)
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == TITLE
        assert body["watchlist_kind"] == WatchlistKind.FOLLOWING.value
        by_key = {
            (e["season"], e["episode"]): (e["submitted"], e["wanted"]) for e in body["episodes"]
        }
        assert by_key == {
            (1, 1): ("submitted", False),
            (1, 2): (None, True),
            (1, 3): (None, False),
            (2, 1): (None, True),
        }

    def test_episodes_need_a_follow(self, app_client, watchlist: WatchlistStore):
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        resp = app_client.get(EPISODES_URL)
        assert resp.status_code == 404
        assert resp.json()["code"] == ErrorCode.WATCHLIST_ITEM_NOT_FOUND.value

    def test_episodes_on_a_movie_is_422(self, app_client):
        assert app_client.get(f"/api/v1/watchlist/movie/{SHOW_ID}/episodes").status_code == 422

    def test_retry_clears_the_submission(self, app_client, watchlist: WatchlistStore):
        watchlist.record_submission(SHOW_ID, 1, 1, "job-1")
        watchlist.ignore_submission_for_job("job-1")
        resp = app_client.delete(f"{EPISODES_URL}/1/1/submission")
        assert resp.status_code == 204
        assert watchlist.submissions(SHOW_ID) == {}
        assert app_client.delete(f"{EPISODES_URL}/1/1/submission").status_code == 204

    def test_check_runs_one_show_and_returns_what_it_submitted(
        self, app_client, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        watchlist.add(MediaType.SHOW, OTHER_SHOW_ID, WatchlistAddRequest(title="other"))
        watchlist.follow(OTHER_SHOW_ID, FollowRequest(start=FollowStart(mode="beginning")))
        torrent_client.pick_torrent.side_effect = [_pick(1, 1), None, _pick(2, 1)]
        resp = app_client.post(CHECK_URL)
        assert resp.status_code == 200
        assert resp.json() == {"submitted": ["S01E01", "S02E01"]}
        assert {j.tmdb_id for j in store.list_jobs()} == {SHOW_ID}
        other = watchlist.get(MediaType.SHOW, OTHER_SHOW_ID)
        assert other is not None and other.follow is not None
        assert other.follow.last_checked_at is None

    def test_check_needs_a_follow(self, app_client, watchlist: WatchlistStore):
        watchlist.remove(MediaType.SHOW, SHOW_ID)
        assert app_client.post(CHECK_URL).status_code == 404

    def test_check_relays_tmdb_unavailable(self, app_client, torrent_client):
        torrent_client.series_episodes.side_effect = AppException(
            status_code=503, code=ErrorCode.TMDB_UNAVAILABLE, detail="down"
        )
        assert app_client.post(CHECK_URL).status_code == 503

    def test_routes_require_api_key(self, unauthed_client):
        assert unauthed_client.get(EPISODES_URL).status_code == 403
        assert unauthed_client.post(CHECK_URL).status_code == 403


ALL_AT_ONCE = {
    "fileName": "Show.S01-S02.COMPLETE.720p",
    "fileUrl": "magnet:?xt=urn:btih:everything",
    "nbSeeders": 40,
}


class TestWholeSeries:
    @pytest.fixture
    def ended(self, followed, torrent_client):
        torrent_client.series_episodes.return_value = _listing(
            _episode(1, 1, 90), _episode(1, 2, 80), _episode(2, 1, 40)
        ).model_copy(update={"status": "Ended"})
        return followed

    async def test_an_ended_show_is_one_download(
        self, poller, ended, store: JobStore, watchlist: WatchlistStore, torrent_client
    ):
        torrent_client.pick_torrent.return_value = ALL_AT_ONCE
        await poller.check_show(ended)
        [job] = store.list_jobs()
        assert (job.season, job.episode) == (None, None)
        assert set(watchlist.submissions(SHOW_ID)) == {(1, 1), (1, 2), (2, 1)}
        [asked] = [c.kwargs for c in torrent_client.pick_torrent.await_args_list]
        assert (asked["whole_series_of"], asked["fallback"]) == (2, False)
        assert asked["aired"] == TODAY - timedelta(days=90)

    async def test_without_one_the_seasons_follow_and_it_is_asked_once(
        self, poller, ended, store: JobStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [None, _pack(1), _pack(2)]
        await poller.check_show(ended)
        assert {(j.season, j.episode) for j in store.list_jobs()} == {(1, None), (2, None)}
        torrent_client.pick_torrent.reset_mock()
        await poller.check_show(ended)
        torrent_client.pick_torrent.assert_not_awaited()

    async def test_a_refused_series_is_not_tried_again(
        self, poller, ended, store: JobStore, torrent_client
    ):
        torrent_client.pick_torrent.side_effect = [ALL_AT_ONCE, _pack(1), _pack(2)]
        accept = torrent_client.download.side_effect
        torrent_client.download.side_effect = _downloader_down()
        await poller.check_show(ended)
        torrent_client.download.side_effect = accept
        await poller.check_show(ended)
        assert {(j.season, j.status) for j in store.list_jobs()} == {
            (None, JobStatus.NEEDS_ATTENTION),
            (1, JobStatus.DOWNLOAD_SUBMITTED),
            (2, JobStatus.DOWNLOAD_SUBMITTED),
        }

    async def test_what_somebody_starts_during_the_search_is_not_fetched_twice(
        self, poller, ended, store: JobStore, torrent_client
    ):
        async def pick(*_, **asked):
            if "whole_series_of" not in asked:
                return _pack(asked["season"])
            store.create_job(
                release_name="By hand", media_type=MediaType.SHOW, tmdb_id=SHOW_ID, season=1
            )
            return ALL_AT_ONCE

        torrent_client.pick_torrent.side_effect = pick
        await poller.check_show(ended)
        started = [j for j in store.list_jobs() if j.status is not JobStatus.DISMISSED]
        assert sorted((j.season, j.release_name == "By hand") for j in started) == [
            (1, True),
            (2, False),
        ]

    async def test_too_big_at_once_goes_by_season(
        self, poller, ended, store: JobStore, torrent_client, mocker
    ):
        mocker.patch.object(
            poller.limits, "is_rest_kept", AsyncMock(side_effect=[False, True, True])
        )
        torrent_client.pick_torrent.side_effect = [ALL_AT_ONCE, _pack(1), _pack(2)]
        await poller.check_show(ended)
        assert {(j.season, j.episode) for j in store.list_jobs()} == {(1, None), (2, None)}

    @pytest.mark.parametrize("change", ["running", "one season", "from later", "in library"])
    async def test_otherwise_it_is_not_asked_for(
        self, poller, ended, watchlist, torrent_client, jellyfin_client, change
    ):
        listing = torrent_client.series_episodes.return_value
        if change == "running":
            torrent_client.series_episodes.return_value = listing.model_copy(
                update={"status": "Returning Series"}
            )
        elif change == "one season":
            torrent_client.series_episodes.return_value = listing.model_copy(
                update={"episodes": listing.episodes[:2]}
            )
        elif change == "from later":
            start = FollowStart(mode=FollowStartMode.FROM, season=1, episode=2)
            watchlist.follow(SHOW_ID, FollowRequest(start=start, resolution=RESOLUTION))
        else:
            jellyfin_client.library_episodes.return_value = LibraryEpisodesResponse(
                tmdb_id=SHOW_ID, episodes=[{"season": 1, "episode": 1}]
            )
        await poller.check_show(ended)
        calls = [c.kwargs for c in torrent_client.pick_torrent.await_args_list]
        assert calls and not any("whole_series_of" in call for call in calls)


def test_a_season_that_waited_for_a_choice_goes_by_episode(tmp_path) -> None:
    path = str(tmp_path / "jobs.db")
    WatchlistStore(path).set_season_mode(SHOW_ID, 1, SeasonFollowMode.PACK_NOT_FOUND, tried=True)
    state = WatchlistStore(path).season_state(SHOW_ID, 1)
    assert state is not None
    assert (state.mode, state.attempts) == (SeasonFollowMode.EPISODES, 1)

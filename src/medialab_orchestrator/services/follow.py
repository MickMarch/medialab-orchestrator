"""The follow poll: what a followed show still wants, and the tick that
fetches it.

A wanted episode is one the follow chose (its start point or seasons, and what
airs from then on unless that is switched off), aired at least
``follow_delay_hours`` ago, not in the library, not the scope of a queued job,
and never submitted by the follow before (``submitted`` and ``ignored`` both
block; Retry clears the record). Every tick walks the unpaused follows and
groups what each wants by season. A complete season nothing has been fetched
from is asked for as one pack, and an ended show nothing was fetched from as
one series first. What is not there in one piece is asked for in smaller ones
in the same check. Everything else goes episode by episode in air order.
Every submission goes through the same path as ``POST /download``. A show that
was just added is looked at without waiting for a tick, and one that takes no
new episodes leaves the list once everything chosen has arrived. See
``docs/specs/watchlist.md``, ``docs/specs/follow-season-packs.md`` and
``docs/specs/right-show.md``.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from math import inf
from time import monotonic
from typing import Any

from medialab_contracts import (
    EpisodeState,
    FollowStartMode,
    FollowState,
    MediaType,
    SeasonFollowMode,
    SeasonFollowState,
    ShowBrowseResponse,
    ShowNumbering,
    SubmissionState,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.copies import LibraryCopies
from medialab_orchestrator.services.deletion import SETTLED_STATUSES
from medialab_orchestrator.services.download import (
    bad_releases,
    create_submitted_job,
    pick_request,
    pick_size,
    submit_job,
)
from medialab_orchestrator.services.limits import Limits, OverLimitError
from medialab_orchestrator.services.movies import MovieFollower
from medialab_orchestrator.services.numbering import (
    absolute_number,
    fetch_numbering,
    numbering_group,
    release_code,
)
from medialab_orchestrator.services.rename import placed_episodes
from medialab_orchestrator.services.shows import browse_show, queued_job_id
from medialab_orchestrator.services.spots import Spots, is_standstill
from medialab_orchestrator.store import (
    JobNotFoundError,
    JobStatus,
    JobStore,
    PipelineJob,
    WatchlistStore,
)
from medialab_orchestrator.store.watchlist import (
    EpisodeKeyTuple,
    LookingFor,
    SubmissionRecord,
    WantedEpisode,
)

PAUSED_POLL_RECHECK_SECONDS = 60.0
# Before a show whose check failed is looked at again.
RETRY_CHECK_SECONDS = 600.0
# How often free spots are looked for.
SPOTS_CHECK_SECONDS = 60.0
# Before a season that goes by episode is looked for in one piece again.
PACK_AGAIN_AFTER = timedelta(days=7)
# How long one check goes on starting searches for a show, so that one of which
# little can be found does not hold up the others. The next check goes on from there.
LOOK_SECONDS_PER_CHECK = 1200.0
# The same for filling free spots, where shows take turns.
LOOK_SECONDS_PER_TURN = 120.0
SPECIALS_SEASON = 0
# TMDB's words for a show that gets no more episodes.
_ENDED_STATUSES = frozenset({"Ended", "Canceled"})


Submissions = dict[EpisodeKeyTuple, SubmissionRecord]


WHOLE_SERIES_CODE = "the whole series"
WHOLE_SERIES_SEASONS_MIN = 2


def episode_code(season: int, episode: int) -> str:
    """``S02E05`` for season 2 episode 5."""
    return f"S{season:02d}E{episode:02d}"


def season_code(season: int) -> str:
    """``S02`` for season 2: a whole-season submission."""
    return f"S{season:02d}"


@dataclass(frozen=True)
class PackProfile:
    """The seeder floor and search timeout one pack attempt runs with."""

    min_seeders: int
    timeout_seconds: int


def pack_profiles() -> tuple[PackProfile, PackProfile]:
    """The standard attempt, and the one that waits longer and takes a rarer copy."""
    return (
        PackProfile(
            min_seeders=int(config.follow_pack_minimum_seeders),
            timeout_seconds=int(config.follow_pack_timeout_seconds),
        ),
        PackProfile(
            min_seeders=int(config.follow_pack_retry_minimum_seeders),
            timeout_seconds=int(config.follow_pack_retry_timeout_seconds),
        ),
    )


def _is_pack_due(state: SeasonFollowState, now: datetime) -> bool:
    """Whether a season that no pack was found for is worth another look. One
    whose pack lacked episodes would only get the same again."""
    tried = state.last_tried_at
    return state.job_id is None and tried is not None and now - tried >= PACK_AGAIN_AFTER


def _is_chosen(episode: EpisodeState, follow: FollowState) -> bool:
    start = follow.start
    is_new = episode.air_date is not None and episode.air_date >= follow.followed_at.date()
    if start.mode is FollowStartMode.SEASONS:
        # A chosen season is whole, also when the rest of it still has to air.
        return episode.season in start.seasons or (is_new and follow.new_episodes)
    if start.mode is FollowStartMode.NEW_ONLY:
        return is_new
    if not follow.new_episodes and (is_new or episode.air_date is None):
        return False
    if start.mode is FollowStartMode.BEGINNING:
        return True
    assert start.season is not None and start.episode is not None
    return (episode.season, episode.episode) >= (start.season, start.episode)


def _is_regular(episode: EpisodeState) -> bool:
    return SPECIALS_SEASON not in (episode.season, release_code(episode)[0])


def _as_meant(browse: ShowBrowseResponse, follow: FollowState) -> FollowState:
    """Without new episodes a start means what was out when it was chosen. Where
    nothing was, it can only have meant what was still to come."""
    if follow.new_episodes or follow.start.mode is FollowStartMode.SEASONS:
        return follow
    if any(_is_regular(e) and _is_chosen(e, follow) for e in browse.episodes):
        return follow
    return follow.model_copy(update={"new_episodes": True})


def _is_season_listed(browse: ShowBrowseResponse, season: int) -> bool:
    """Whether TMDB lists every episode it announces for the season."""
    listed = sum(episode.season == season for episode in browse.episodes)
    counted = next((s.episode_count for s in browse.seasons if s.season == season), 0)
    upcoming = browse.next_episode
    return bool(listed) and listed >= counted and (upcoming is None or upcoming.season != season)


def is_complete(
    browse: ShowBrowseResponse,
    follow: FollowState,
    submissions: Submissions,
    unsettled_jobs: set[str],
) -> bool:
    """Whether a follow without new episodes has nothing left to do: every chosen
    episode, one that still has to air included, arrived or was given up. Until
    its jobs are settled the follow stays, since the rename reads its numbering.
    A follow that has chosen nothing yet is not complete."""
    if follow.new_episodes:
        return False
    meant = _as_meant(browse, follow)
    chosen = [e for e in browse.episodes if _is_regular(e) and _is_chosen(e, meant)]
    # What still had to air when it was chosen counts once all of it is known.
    seasons = {e.season for e in chosen} if meant.new_episodes else set(follow.start.seasons)
    if browse.status in _ENDED_STATUSES:
        chosen = [episode for episode in chosen if episode.air_date is not None]

    def is_settled(episode: EpisodeState) -> bool:
        if episode.queued_job_id is not None:
            return False
        submission = submissions.get((episode.season, episode.episode))
        return episode.in_library or (
            submission is not None and submission[1] not in unsettled_jobs
        )

    return (
        bool(chosen)
        and all(_is_season_listed(browse, season) for season in seasons)
        and all(is_settled(episode) for episode in chosen)
    )


def _aired_long_enough(episode: EpisodeState, *, now: datetime, delay_hours: int) -> bool:
    """The air date (taken as the start of that day, UTC) plus the delay has passed."""
    if episode.air_date is None:
        return False
    aired_at = datetime.combine(episode.air_date, time.min, tzinfo=UTC)
    return aired_at + timedelta(hours=delay_hours) <= now


def is_wanted(
    episode: EpisodeState,
    follow: FollowState,
    submissions: Submissions,
    *,
    now: datetime,
    delay_hours: int,
) -> bool:
    return (
        _is_regular(episode)
        and _is_chosen(episode, follow)
        and _aired_long_enough(episode, now=now, delay_hours=delay_hours)
        and not episode.in_library
        and episode.queued_job_id is None
        and (episode.season, episode.episode) not in submissions
    )


def pack_season(episode: EpisodeState) -> int:
    """The season a pack is searched by: the release season, canonical when unmapped."""
    return release_code(episode)[0]


def _is_mapped(browse: ShowBrowseResponse) -> bool:
    return any(episode.release_season is not None for episode in browse.episodes)


def season_episodes(browse: ShowBrowseResponse, season: int) -> list[EpisodeState]:
    """The episodes one pack season covers."""
    return [episode for episode in browse.episodes if pack_season(episode) == season]


def _first_aired(browse: ShowBrowseResponse, season: int) -> date | None:
    dates = [e.air_date for e in season_episodes(browse, season) if e.air_date is not None]
    return min(dates, default=None)


def _next_episode_pack_season(browse: ShowBrowseResponse) -> int | None:
    upcoming = browse.next_episode
    if upcoming is None:
        return None
    match = next(
        (
            e
            for e in browse.episodes
            if (e.season, e.episode) == (upcoming.season, upcoming.episode)
        ),
        None,
    )
    return pack_season(match) if match is not None else upcoming.season


def pack_eligible(
    browse: ShowBrowseResponse,
    season: int,
    submissions: Submissions,
    *,
    now: datetime,
    delay_hours: int,
) -> bool:
    """Whether the season may be fetched as one pack: it is complete and
    nothing of it is in the library, queued, or recorded as submitted.
    Complete means TMDB's next episode is not in this season, the season lists
    as many episodes as TMDB counts for it, and every one aired at least the
    delay ago. Specials never qualify."""
    if season == SPECIALS_SEASON:
        return False
    episodes = season_episodes(browse, season)
    if not episodes:
        return False
    if _next_episode_pack_season(browse) == season:
        return False
    # TMDB's per-season count is canonical; a release season has no count of its own.
    counted = next((s.episode_count for s in browse.seasons if s.season == season), 0)
    if not _is_mapped(browse) and counted and len(episodes) < counted:
        return False
    return all(
        _aired_long_enough(episode, now=now, delay_hours=delay_hours)
        and not episode.in_library
        and episode.queued_job_id is None
        and (episode.season, episode.episode) not in submissions
        for episode in episodes
    )


def whole_series_seasons(
    browse: ShowBrowseResponse,
    wanted: list[EpisodeState],
    submissions: Submissions,
    *,
    now: datetime,
    delay_hours: int,
) -> int | None:
    """How many seasons there are when all of a show may be fetched as one: it
    has ended, everything is wanted, and nothing is there or on its way.
    ``None`` otherwise, also when releases count its seasons differently."""
    seasons = sorted({e.season for e in browse.episodes if e.season != SPECIALS_SEASON})
    if (
        browse.status not in _ENDED_STATUSES
        or len(seasons) < WHOLE_SERIES_SEASONS_MIN
        or seasons != list(range(1, len(seasons) + 1))
        or _is_mapped(browse)
        or {pack_season(e) for e in wanted} != set(seasons)
        or len(wanted) != sum(len(season_episodes(browse, season)) for season in seasons)
    ):
        return None
    is_untouched = all(
        pack_eligible(browse, season, submissions, now=now, delay_hours=delay_hours)
        for season in seasons
    )
    return len(seasons) if is_untouched else None


def _seasons_in_order(wanted: list[EpisodeState]) -> list[int]:
    """Season numbers in the order the wanted episodes (already in air order) reach them."""
    return list(dict.fromkeys(pack_season(episode) for episode in wanted))


def wanted_episodes(
    browse: ShowBrowseResponse,
    follow: FollowState,
    submissions: Submissions,
    *,
    now: datetime,
    delay_hours: int,
) -> list[EpisodeState]:
    """The episodes the follow should fetch, oldest first."""
    follow = _as_meant(browse, follow)
    wanted = [
        episode
        for episode in browse.episodes
        if is_wanted(episode, follow, submissions, now=now, delay_hours=delay_hours)
    ]
    # Every wanted episode has an air date; season and episode break same-day ties.
    return sorted(wanted, key=lambda e: (e.air_date or date.min, e.season, e.episode))


def asked_episodes(
    browse: ShowBrowseResponse,
    follow: FollowState,
    submissions: Submissions,
    *,
    now: datetime,
    delay_hours: int,
) -> list[EpisodeState]:
    """Every chosen episode that is out, whether or not it is there already, except
    what was deleted or given up on purpose."""
    meant = _as_meant(browse, follow)

    def is_dropped(episode: EpisodeState) -> bool:
        state, _ = submissions.get((episode.season, episode.episode), (None, None))
        return state is SubmissionState.IGNORED and not episode.in_library

    return [
        episode
        for episode in browse.episodes
        if _is_regular(episode)
        and _is_chosen(episode, meant)
        and not is_dropped(episode)
        and _aired_long_enough(episode, now=now, delay_hours=delay_hours)
    ]


def annotate_follow(
    browse: ShowBrowseResponse,
    follow: FollowState,
    submissions: Submissions,
    *,
    now: datetime,
    delay_hours: int,
) -> ShowBrowseResponse:
    """The browse view with ``submitted`` and ``wanted`` filled per episode."""
    follow = _as_meant(browse, follow)
    episodes = [
        episode.model_copy(
            update={
                "submitted": _submission_state(submissions, episode),
                "wanted": is_wanted(episode, follow, submissions, now=now, delay_hours=delay_hours),
            }
        )
        for episode in browse.episodes
    ]
    return browse.model_copy(update={"episodes": episodes})


def _submission_state(submissions: Submissions, episode: EpisodeState) -> Any:
    record = submissions.get((episode.season, episode.episode))
    return record[0] if record is not None else None


@dataclass
class _Round:
    """What happened to a show since its last regular check."""

    looked_for: set[EpisodeKeyTuple] = field(default_factory=set)
    rests_until: float = 0.0
    """No spot is filled before then."""
    is_regular: bool = True
    """Whether the regular check itself is under way."""
    is_series_looked_for: bool = False


class FollowPoller:
    """Ticks over every unpaused follow. Settings are read from config on every
    use so a runtime change applies at the next tick."""

    def __init__(
        self,
        *,
        store: JobStore,
        watchlist: WatchlistStore,
        torrent_client: TorrentDownloaderClient,
        jellyfin_client: JellyfinClient,
    ) -> None:
        self._store = store
        self._watchlist = watchlist
        self._torrent = torrent_client
        self._jellyfin = jellyfin_client
        self._added: dict[int, None] = {}
        self._retries: dict[int, asyncio.TimerHandle] = {}
        self._woken: asyncio.Event | None = None
        self._checking: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # When an episode was last looked for in vain.
        self._missed: dict[tuple[int, int, int], float] = {}
        self._rounds: defaultdict[int, _Round] = defaultdict(_Round)
        self._spots = Spots()
        self.copies = LibraryCopies(
            store=store,
            watchlist=watchlist,
            torrent_client=torrent_client,
            jellyfin_client=jellyfin_client,
        )
        self.limits = Limits(store=store, torrent_client=torrent_client)
        self.movies = MovieFollower(
            store=store,
            watchlist=watchlist,
            torrent_client=torrent_client,
            copies=self.copies,
            limits=self.limits,
        )

    def turn(self, tmdb_id: int) -> asyncio.Lock:
        """Held by whoever looks for copies of a show, so that no two fetch the same."""
        return self._checking[tmdb_id]

    def wake(self, tmdb_id: int) -> None:
        """Look at a show that was just added or changed, before the next tick."""
        self._added[tmdb_id] = None
        if self._woken is not None:
            self._woken.set()

    async def run_added(self) -> None:
        """Check each show that ``wake`` names, unless the poll is paused. What a
        show wants is not known before its first check, so those come first, and so
        do shows last checked before what was asked for was kept."""
        run_in_background()
        self._woken = woken = asyncio.Event()
        for tmdb_id, looking_for in self._watchlist.looking_for().items():
            if looking_for is None or looking_for.asked is None:
                self.wake(tmdb_id)
        while True:
            await woken.wait()
            woken.clear()
            while self._added:
                tmdb_id = next(iter(self._added))
                del self._added[tmdb_id]
                if float(config.follow_poll_interval_seconds) > 0:
                    await self._check_or_retry(tmdb_id)

    async def _check_or_retry(self, tmdb_id: int) -> None:
        """Check a show, and again soon when that fails. One retry waits at a time."""
        if (waiting := self._retries.pop(tmdb_id, None)) is not None:
            waiting.cancel()
        if not await self._check_quietly(tmdb_id):
            loop = asyncio.get_running_loop()
            self._retries[tmdb_id] = loop.call_later(RETRY_CHECK_SECONDS, self.wake, tmdb_id)

    async def _check_quietly(self, tmdb_id: int) -> bool:
        """Whether the check ran to its end, or had nothing to do."""
        # Another show can take long; this one may have changed meanwhile.
        current = self._watchlist.get(MediaType.SHOW, tmdb_id)
        if current is None or not self._is_downloaded(tmdb_id):
            return True
        try:
            await self.check_show(current)
        except Exception as exc:  # one bad show must not stop the others
            app_logger.warning("Follow poll: show %d raised: %s", tmdb_id, exc)
            return False
        return True

    async def run(self) -> None:
        """Tick forever; the interval is re-read before every sleep and 0 pauses
        the poll (checked again after ``PAUSED_POLL_RECHECK_SECONDS``)."""
        run_in_background()
        while True:
            interval = float(config.follow_poll_interval_seconds)
            if interval <= 0:
                await asyncio.sleep(PAUSED_POLL_RECHECK_SECONDS)
                continue
            await asyncio.sleep(interval)
            await self.tick()

    async def run_spots(self) -> None:
        """Fill the spots that came free, unless the poll is paused."""
        run_in_background()
        while True:
            await asyncio.sleep(SPOTS_CHECK_SECONDS)
            if float(config.follow_poll_interval_seconds) > 0:
                try:
                    await self.fill_spots()
                except Exception as exc:  # noqa: BLE001 - the loop must go on
                    app_logger.warning("Follow poll: free spots not filled: %s", exc)

    async def fill_spots(self) -> None:
        """Go on with each show that has fewer downloads going than it may, and
        episodes that were not looked for since its last regular check."""
        open_shows = [
            tmdb_id
            for tmdb_id, looking_for in self._watchlist.looking_for().items()
            if looking_for is not None and self._has_more_to_look_for(tmdb_id, looking_for)
        ]
        if not open_shows:
            return
        payload = await self._torrent.transfers()
        self._spots.look(self._store.list_jobs(), payload)
        for tmdb_id in open_shows:
            jobs = self._store.list_jobs_for_title(MediaType.SHOW, tmdb_id)
            item = self._watchlist.get(MediaType.SHOW, tmdb_id)
            if (
                item is None
                or not self._is_downloaded(tmdb_id)
                or self._checking[tmdb_id].locked()
                or self._spots.taken(jobs, payload) >= int(config.follow_max_submissions_per_tick)
            ):
                continue
            try:
                await self.check_show(item, is_regular=False)
            except Exception as exc:  # noqa: BLE001 - one bad show must not stop the others
                app_logger.warning("Follow poll: show %d not gone on with: %s", tmdb_id, exc)

    def _has_more_to_look_for(self, tmdb_id: int, looking_for: LookingFor) -> bool:
        this_round = self._rounds[tmdb_id]
        return monotonic() >= this_round.rests_until and any(
            (episode.season, episode.episode) not in this_round.looked_for
            for episode in looking_for.episodes
        )

    async def count_free(self, tmdb_id: int, *, is_regular: bool | None = None) -> int:
        """How many downloads the show may start. At a standstill only a regular
        check tries one; ``is_regular`` defaults to whether this round is one."""
        if is_regular is None:
            is_regular = self._rounds[tmdb_id].is_regular
        try:
            payload = await self._torrent.transfers()
        except AppException:
            payload = None
        jobs = self._store.list_jobs_for_title(MediaType.SHOW, tmdb_id)
        free = int(config.follow_max_submissions_per_tick) - self._spots.taken(jobs, payload)
        if free <= 0 and is_regular and is_standstill(jobs, payload):
            # One that works shows that it was not the connection.
            return 1
        return max(free, 0)

    async def tick(self) -> None:
        """One pass over every unpaused follow, and the old copies that could
        not be replaced before. Never raises."""
        for item in self._watchlist.list(MediaType.SHOW, WatchlistKind.FOLLOWING):
            await self._check_or_retry(item.tmdb_id)
        await self.movies.tick()
        for job in self._store.list_jobs(status=JobStatus.DONE):
            await self.copies.replace_old(job)

    def _is_downloaded(self, tmdb_id: int) -> bool:
        """Whether the show is followed, and not for updates only, right now."""
        item = self._watchlist.get(MediaType.SHOW, tmdb_id)
        return item is not None and item.follow is not None and not item.follow.paused

    async def check_show(self, item: WatchlistItem, *, is_regular: bool = True) -> list[str]:
        """Fetch the wanted episodes of one follow until it has as many downloads
        going as it may, and return the codes submitted. A downloader error stops
        the show for this tick; the check is stamped either way. Errors fetching
        the show view propagate. One check of a show at a time, so nothing is
        fetched twice. Between regular checks only what was not looked for since
        the last one is."""
        async with self._checking[item.tmdb_id]:
            current = self._watchlist.get(MediaType.SHOW, item.tmdb_id)
            if current is None or current.follow is None:
                return []
            if is_regular:
                self._rounds[item.tmdb_id] = _Round()
            self._rounds[item.tmdb_id].is_regular = is_regular
            try:
                return await self._check(current, current.follow)
            except Exception:
                self._rest(item.tmdb_id, RETRY_CHECK_SECONDS)
                raise

    def _rest(self, tmdb_id: int, seconds: float) -> None:
        this_round = self._rounds[tmdb_id]
        this_round.rests_until = max(this_round.rests_until, monotonic() + seconds)

    async def _check(self, item: WatchlistItem, follow: FollowState) -> list[str]:
        now = datetime.now(UTC)
        submitted: list[str] = []
        try:
            numbering = await fetch_numbering(self._torrent, item.tmdb_id, numbering_group(follow))
            browse = await browse_show(
                item.tmdb_id,
                torrent=self._torrent,
                jellyfin=self._jellyfin,
                store=self._store,
                watchlist=self._watchlist,
                numbering=numbering,
                # Unread, everything that is there would be fetched again.
                is_library_required=True,
            )
            self._want_what_packs_lack(item.tmdb_id)
            submissions = self._watchlist.submissions(item.tmdb_id)
            delay_hours = int(config.follow_delay_hours)
            wanted = wanted_episodes(browse, follow, submissions, now=now, delay_hours=delay_hours)
            # The searches below can take minutes.
            self._note_missing(browse, follow, now=now, delay_hours=delay_hours)
            await self._submit_wanted(
                browse,
                follow,
                wanted,
                submitted,
                submissions,
                numbering,
                now=now,
                delay_hours=delay_hours,
            )
        finally:
            self._watchlist.mark_checked(
                item.tmdb_id, now, last_submitted=submitted[-1] if submitted else None
            )
        self._note_missing(browse, follow, now=now, delay_hours=delay_hours)
        self._end_if_complete(browse, follow)
        return submitted

    def _note_missing(
        self, browse: ShowBrowseResponse, follow: FollowState, *, now: datetime, delay_hours: int
    ) -> None:
        """Keep which episodes are still looked for."""
        submissions = self._watchlist.submissions(browse.tmdb_id)
        wanted = [
            WantedEpisode(episode.season, episode.episode, pack_season(episode))
            for episode in wanted_episodes(
                browse, follow, submissions, now=now, delay_hours=delay_hours
            )
        ]
        asked = asked_episodes(browse, follow, submissions, now=now, delay_hours=delay_hours)
        self._watchlist.set_looking_for(
            browse.tmdb_id,
            LookingFor(
                now,
                wanted,
                [WantedEpisode(e.season, e.episode, pack_season(e)) for e in asked],
                [(e.season, e.episode) for e in asked if e.in_library],
            ),
        )

    def _want_what_packs_lack(self, tmdb_id: int) -> None:
        """Every episode counts as fetched while its pack downloads. What the
        pack turned out not to contain is wanted again, one by one."""
        by_job: defaultdict[str, set[EpisodeKeyTuple]] = defaultdict(set)
        for episode, (state, job_id) in self._watchlist.submissions(tmdb_id).items():
            if state is SubmissionState.SUBMITTED and job_id is not None:
                by_job[job_id].add(episode)
        for job_id, episodes in by_job.items():
            try:
                job = self._store.get_job_by_id(job_id)
            except JobNotFoundError:
                continue
            if job.episode is not None or job.status is not JobStatus.DONE:
                continue
            placed = placed_episodes(job.placed_paths or [])
            # Without a single name that tells, nothing is known about the pack.
            missing = sorted(episodes - placed) if placed else []
            for season, number in missing:
                self._watchlist.clear_submission(tmdb_id, season, number)
                self._rounds[tmdb_id].looked_for.discard((season, number))
            if missing and job.season is not None:
                # The same pack would be found again.
                self._watchlist.set_season_mode(tmdb_id, job.season, SeasonFollowMode.EPISODES)

    def _end_if_complete(self, browse: ShowBrowseResponse, follow: FollowState) -> None:
        current = self._watchlist.get(MediaType.SHOW, browse.tmdb_id)
        if current is None or current.follow is None:
            return
        # Changed while this ran: the check of the change decides.
        is_same = (current.follow.start, current.follow.new_episodes, current.follow.paused) == (
            follow.start,
            follow.new_episodes,
            follow.paused,
        )
        unsettled = {
            job.id
            for job in self._store.list_jobs_for_title(MediaType.SHOW, browse.tmdb_id)
            if job.status not in SETTLED_STATUSES
        }
        submissions = self._watchlist.submissions(browse.tmdb_id)
        if is_same and is_complete(browse, follow, submissions, unsettled):
            self._watchlist.remove(MediaType.SHOW, browse.tmdb_id)
            app_logger.info("Follow poll: %s has everything that was chosen", browse.title)

    async def _submit_wanted(
        self,
        browse: ShowBrowseResponse,
        follow: FollowState,
        wanted: list[EpisodeState],
        submitted: list[str],
        submissions: Submissions,
        numbering: ShowNumbering | None,
        *,
        now: datetime,
        delay_hours: int,
    ) -> None:
        """Up to the limit of whoever added the show. See ``_submit_in_order``."""
        try:
            await self._submit_in_order(
                browse, follow, wanted, submitted, submissions, numbering, now, delay_hours
            )
        except OverLimitError:
            self._rest(browse.tmdb_id, inf)
            return
        except AppException as exc:
            self._rest(browse.tmdb_id, RETRY_CHECK_SECONDS)
            app_logger.warning(
                "Follow poll: show %d stopped for this tick: %s", browse.tmdb_id, exc.detail
            )
            return
        self.limits.requests.drop_listed(MediaType.SHOW, browse.tmdb_id)

    async def _submit_in_order(
        self,
        browse: ShowBrowseResponse,
        follow: FollowState,
        wanted: list[EpisodeState],
        submitted: list[str],
        submissions: Submissions,
        numbering: ShowNumbering | None,
        now: datetime,
        delay_hours: int,
    ) -> None:
        """The whole series where it qualifies, else season by season in air
        order: the pack where the season qualifies and was not looked for
        before, otherwise the episodes one at a time. A pack counts as one
        download. What was looked for in vain before goes last, and no search is
        started once the time is up."""
        this_round = self._rounds[browse.tmdb_id]
        until = monotonic() + (
            LOOK_SECONDS_PER_CHECK if this_round.is_regular else LOOK_SECONDS_PER_TURN
        )
        looked_for = this_round.looked_for
        wanted = [e for e in wanted if (e.season, e.episode) not in looked_for]
        free = await self.count_free(browse.tmdb_id)
        missed_before = dict(self._missed)

        def last_missed(episode: EpisodeState) -> float | None:
            return missed_before.get((browse.tmdb_id, episode.season, episode.episode))

        def is_over() -> bool:
            return (
                len(submitted) >= free
                or monotonic() >= until
                or not self._is_downloaded(browse.tmdb_id)
            )

        if is_over():
            return
        states = self._watchlist.season_states(browse.tmdb_id)
        count = whole_series_seasons(browse, wanted, submissions, now=now, delay_hours=delay_hours)
        # A season that was looked at means the series was looked for before.
        if count is not None and not states and not this_round.is_series_looked_for:
            is_found = await self._try_series(browse, follow, count, submitted)
            this_round.is_series_looked_for = True
            if is_found:
                return
        again: list[EpisodeState] = []
        fallen_back: set[int] = set()

        async def try_episode(episode: EpisodeState) -> None:
            is_rare = pack_season(episode) in fallen_back
            await self._try_episode(
                browse, follow, episode, submitted, numbering, takes_rare=is_rare
            )
            looked_for.add((episode.season, episode.episode))

        for season in _seasons_in_order(wanted):
            if is_over():
                return
            state = states.get(season)
            has_fallen_back = state is not None and state.mode is SeasonFollowMode.EPISODES
            if (state is None or not has_fallen_back or _is_pack_due(state, now)) and pack_eligible(
                browse, season, submissions, now=now, delay_hours=delay_hours
            ):
                if await self._try_pack(browse, follow, season, submitted):
                    looked_for.update(
                        (e.season, e.episode) for e in wanted if pack_season(e) == season
                    )
                    continue
                has_fallen_back = True
            if has_fallen_back:
                fallen_back.add(season)
            for episode in wanted:
                if pack_season(episode) != season:
                    continue
                if last_missed(episode) is not None:
                    again.append(episode)
                    continue
                if is_over():
                    return
                await try_episode(episode)
        for episode in sorted(again, key=lambda e: last_missed(e) or 0.0):
            if is_over():
                return
            await try_episode(episode)

    def _identity(
        self, browse: ShowBrowseResponse, episode: EpisodeState | None = None
    ) -> dict[str, Any]:
        """What keeps a pick from being another show with a similar name."""
        scope = {} if episode is None else {"season": episode.season, "episode": episode.episode}
        return {
            "title": browse.title,
            "year": int(browse.year) if browse.year else None,
            "tmdb_id": browse.tmdb_id,
            "exclude": bad_releases(self._store, MediaType.SHOW, browse.tmdb_id, **scope),
        }

    async def _try_episode(
        self,
        browse: ShowBrowseResponse,
        follow: FollowState,
        episode: EpisodeState,
        submitted: list[str],
        numbering: ShowNumbering | None,
        *,
        takes_rare: bool,
    ) -> None:
        """Searched by release code and absolute number; the job scope and the
        submission stay canonical. ``takes_rare`` is for a season that is not
        there in one piece: its copies are as rare as the pack was allowed to be."""
        season, number = release_code(episode)
        result = await self._torrent.pick_torrent(
            browse.title,
            season=season,
            episode=number,
            resolution=follow.resolution,
            min_seeders=int(
                config.follow_pack_retry_minimum_seeders
                if takes_rare
                else config.follow_minimum_seeders
            ),
            absolute=absolute_number(numbering, episode),
            prefer_multi_audio=follow.prefer_multi_audio,
            aired=episode.air_date,
            on_miss=lambda reason: self._watchlist.record_miss(
                MediaType.SHOW, browse.tmdb_id, reason, (episode.season, episode.episode)
            ),
            **self._identity(browse, episode),
        )
        if result is None:
            self._missed[browse.tmdb_id, episode.season, episode.episode] = monotonic()
            return
        self._watchlist.forget_miss(
            MediaType.SHOW, browse.tmdb_id, (episode.season, episode.episode)
        )
        code = episode_code(season, number)
        # The job keeps the canonical scope, like a manual download, so the
        # browse view and the next tick see the episode as queued.
        job = await self._submit(browse, result, season=episode.season, episode=episode.episode)
        if job.status is JobStatus.DISMISSED:
            return
        self._watchlist.record_submission(browse.tmdb_id, episode.season, episode.episode, job.id)
        self._log_submission(browse, code, job)
        submitted.append(code)

    async def _try_series(
        self, browse: ShowBrowseResponse, follow: FollowState, count: int, submitted: list[str]
    ) -> bool:
        """One download with everything, in the resolution that was asked for: a
        lower one is no reason to pass by the seasons. ``False`` sends the
        caller on to them, also when all at once is over the limit."""
        result = await self._torrent.pick_torrent(
            browse.title,
            whole_series_of=count,
            resolution=follow.resolution,
            fallback=False,
            min_seeders=pack_profiles()[0].min_seeders,
            timeout_seconds=pack_profiles()[0].timeout_seconds,
            prefer_multi_audio=follow.prefer_multi_audio,
            aired=_first_aired(browse, 1),
            **self._identity(browse),
        )
        if result is None or not self._is_downloaded(browse.tmdb_id):
            return False
        # Asked for once: a release that is refused must not come back every time.
        self._watchlist.set_season_mode(browse.tmdb_id, 1, SeasonFollowMode.PACK, tried=True)
        try:
            job = await self._submit(browse, result, season=None, episode=None)
        except OverLimitError:
            return False
        if job.status is JobStatus.DISMISSED:
            return False
        for season in range(1, count + 1):
            self._record_pack(browse, season, job)
        self._log_submission(browse, WHOLE_SERIES_CODE, job)
        submitted.append(WHOLE_SERIES_CODE)
        return True

    async def _try_pack(
        self, browse: ShowBrowseResponse, follow: FollowState, season: int, submitted: list[str]
    ) -> bool:
        """Look for the season in one piece, then once more for a rarer copy.
        Found: one season job and a submission for every episode of it.
        Missing: the season goes by episode from here on, and ``False``."""
        for profile in pack_profiles():
            result = await self._torrent.pick_torrent(
                browse.title,
                season=season,
                resolution=follow.resolution,
                min_seeders=profile.min_seeders,
                timeout_seconds=profile.timeout_seconds,
                prefer_multi_audio=follow.prefer_multi_audio,
                aired=_first_aired(browse, season),
                **self._identity(browse),
            )
            if not self._is_downloaded(browse.tmdb_id):
                return False
            if result is not None:
                break
        code = season_code(season)
        if result is None:
            self._watchlist.set_season_mode(
                browse.tmdb_id, season, SeasonFollowMode.EPISODES, tried=True
            )
            app_logger.info(
                "Follow poll: %s %s: no season pack found, going by episode", browse.title, code
            )
            return False
        job = await self._submit(browse, result, season=season, episode=None)
        if job.status is JobStatus.DISMISSED:
            return True
        self._record_pack(browse, season, job)
        self._log_submission(browse, code, job)
        submitted.append(code)
        return True

    def _record_pack(self, browse: ShowBrowseResponse, season: int, job: PipelineJob) -> None:
        for episode in season_episodes(browse, season):
            self._watchlist.record_submission(
                browse.tmdb_id, episode.season, episode.episode, job.id
            )
        self._watchlist.set_season_mode(
            browse.tmdb_id, season, SeasonFollowMode.PACK, tried=True, job_id=job.id
        )

    async def _submit(
        self,
        browse: ShowBrowseResponse,
        result: dict[str, Any],
        *,
        season: int | None,
        episode: int | None,
    ) -> PipelineJob:
        request = pick_request(
            result,
            media_type=MediaType.SHOW,
            tmdb_id=browse.tmdb_id,
            season=season,
            episode=episode,
        )
        item = self._watchlist.get(MediaType.SHOW, browse.tmdb_id)
        if season is None:
            scope = browse.episodes
        elif episode is None:
            scope = season_episodes(browse, season)
        else:
            scope = [e for e in browse.episodes if (e.season, e.episode) == (season, episode)]
        size = pick_size(result)
        if item is not None and not await self.limits.is_rest_kept(
            item,
            is_allowed=self._watchlist.is_rest_allowed(MediaType.SHOW, browse.tmdb_id),
            size_bytes=size,
            asks_admin=season is not None,
        ):
            raise OverLimitError
        job = create_submitted_job(
            self._store,
            request,
            added_by=item.added_by.id if item is not None and item.added_by else None,
            size_bytes=size,
            is_picked=True,
        )
        try:
            return await submit_job(
                job,
                request,
                store=self._store,
                torrent=self._torrent,
                takes_from_gone=True,
                is_wanted=lambda: (
                    self._is_downloaded(browse.tmdb_id) and not self._is_on_its_way(scope, job)
                ),
            )
        except AppException:
            # One that is refused needs attention, and each try would leave one
            # more. A known dead release under another name is only put aside.
            if self._store.get_job_by_id(job.id).status is not JobStatus.DISMISSED:
                self._rest(browse.tmdb_id, inf)
            raise

    def _is_on_its_way(self, episodes: list[EpisodeState], own: PipelineJob) -> bool:
        """Whether somebody started a download of any of them during the search."""
        jobs = [
            job
            for job in self._store.list_jobs_for_title(MediaType.SHOW, own.tmdb_id)
            if job.id != own.id
        ]
        return any(queued_job_id(jobs, episode) is not None for episode in episodes)

    def _log_submission(self, browse: ShowBrowseResponse, code: str, job: PipelineJob) -> None:
        app_logger.info("Follow poll: %s %s submitted as job %s", browse.title, code, job.id)

"""The follow poll: what a followed show still wants, and the tick that
fetches it.

A wanted episode is one the follow chose (its start point or seasons, and what
airs from then on unless that is switched off), aired at least
``follow_delay_hours`` ago, not in the library, not the scope of a queued job,
and never submitted by the follow before (``submitted`` and ``ignored`` both
block; Retry clears the record). Every tick walks the unpaused follows and
groups what each wants by season. A complete season nothing has been fetched
from is asked for as one pack; a missing pack parks the season until the
user decides. Everything else is asked for episode by episode in air order.
Every submission goes through the same path as ``POST /download``. A show that
was just added is looked at without waiting for a tick, and one that takes no
new episodes leaves the list once everything chosen has arrived. See
``docs/specs/watchlist.md`` and ``docs/specs/follow-season-packs.md``.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from medialab_contracts import (
    EpisodeState,
    FollowStartMode,
    FollowState,
    MediaType,
    SeasonFollowMode,
    ShowBrowseResponse,
    ShowNumbering,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.copies import LibraryCopies
from medialab_orchestrator.services.deletion import SETTLED_STATUSES
from medialab_orchestrator.services.download import (
    create_submitted_job,
    pick_request,
    pick_size,
    submit_job,
)
from medialab_orchestrator.services.limits import Limits, OverLimitError
from medialab_orchestrator.services.movies import MovieFollower
from medialab_orchestrator.services.notify import (
    pack_not_found_notice,
    post_discord,
)
from medialab_orchestrator.services.numbering import (
    absolute_number,
    fetch_numbering,
    numbering_group,
    release_code,
)
from medialab_orchestrator.services.shows import browse_show
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob, WatchlistStore
from medialab_orchestrator.store.watchlist import (
    EpisodeKeyTuple,
    LookingFor,
    SubmissionRecord,
    WantedEpisode,
)

PAUSED_POLL_RECHECK_SECONDS = 60.0
# Before a show whose check failed is looked at again.
RETRY_CHECK_SECONDS = 600.0
SPECIALS_SEASON = 0
# TMDB's words for a show that gets no more episodes.
_ENDED_STATUSES = frozenset({"Ended", "Canceled"})


Submissions = dict[EpisodeKeyTuple, SubmissionRecord]


# Season modes under which the poll asks for the pack.
_PACK_SEARCH_MODES = frozenset(
    {
        SeasonFollowMode.PACK,
        SeasonFollowMode.PACK_RETRY_TIMEOUT,
        SeasonFollowMode.PACK_RETRY_SEEDERS,
    }
)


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


def pack_profile(mode: SeasonFollowMode) -> PackProfile:
    """The standard pack profile, or the one relaxation the user chose."""
    min_seeders = int(config.follow_pack_minimum_seeders)
    timeout = int(config.follow_pack_timeout_seconds)
    if mode is SeasonFollowMode.PACK_RETRY_TIMEOUT:
        timeout = int(config.follow_pack_retry_timeout_seconds)
    elif mode is SeasonFollowMode.PACK_RETRY_SEEDERS:
        min_seeders = int(config.follow_pack_retry_minimum_seeders)
    return PackProfile(min_seeders=min_seeders, timeout_seconds=timeout)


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


def _identity(browse: ShowBrowseResponse) -> dict[str, Any]:
    """What keeps a pick from being another show with a similar name."""
    return {
        "title": browse.title,
        "year": int(browse.year) if browse.year else None,
        "tmdb_id": browse.tmdb_id,
    }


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

    def wake(self, tmdb_id: int) -> None:
        """Look at a show that was just added or changed, before the next tick."""
        self._added[tmdb_id] = None
        if self._woken is not None:
            self._woken.set()

    async def run_added(self) -> None:
        """Check each show that ``wake`` names, unless the poll is paused. What a
        show wants is not known before its first check, so those come first."""
        self._woken = woken = asyncio.Event()
        for tmdb_id, looking_for in self._watchlist.looking_for().items():
            if looking_for is None:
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
        while True:
            interval = float(config.follow_poll_interval_seconds)
            if interval <= 0:
                await asyncio.sleep(PAUSED_POLL_RECHECK_SECONDS)
                continue
            await asyncio.sleep(interval)
            await self.tick()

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

    async def check_show(self, item: WatchlistItem) -> list[str]:
        """Fetch the wanted episodes of one follow, up to the per-tick cap, and
        return the codes submitted. A downloader error stops the show for this
        tick; the check is stamped either way. Errors fetching the show view
        propagate. One check of a show at a time, so nothing is fetched twice."""
        async with self._checking[item.tmdb_id]:
            current = self._watchlist.get(MediaType.SHOW, item.tmdb_id)
            if current is None or current.follow is None:
                return []
            return await self._check(current, current.follow)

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
        """Keep which episodes are still looked for. A season without a
        download is not looked for: it waits for a decision, until nothing of
        it is wanted anymore."""
        submissions = self._watchlist.submissions(browse.tmdb_id)
        wanted = [
            WantedEpisode(episode.season, episode.episode, pack_season(episode))
            for episode in wanted_episodes(
                browse, follow, submissions, now=now, delay_hours=delay_hours
            )
        ]
        undecided = set(self._watchlist.undecided_seasons().get(browse.tmdb_id, []))
        self._watchlist.forget_undecided(
            browse.tmdb_id, undecided - {episode.pack_season for episode in wanted}
        )
        self._watchlist.set_looking_for(
            browse.tmdb_id,
            LookingFor(now, [e for e in wanted if e.pack_season not in undecided]),
        )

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
            return
        except AppException as exc:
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
        """Season by season in air order: the pack where the season qualifies
        and its mode asks for one, otherwise the episodes one at a time. A
        season parked at ``pack_not_found`` is skipped. A pack counts as one
        submission against the per-tick cap."""
        cap = int(config.follow_max_submissions_per_tick)
        states = self._watchlist.season_states(browse.tmdb_id)
        for season in _seasons_in_order(wanted):
            if len(submitted) >= cap or not self._is_downloaded(browse.tmdb_id):
                return
            state = states.get(season)
            mode = state.mode if state is not None else SeasonFollowMode.PACK
            if mode is SeasonFollowMode.PACK_NOT_FOUND:
                continue
            if mode in _PACK_SEARCH_MODES and pack_eligible(
                browse, season, submissions, now=now, delay_hours=delay_hours
            ):
                await self._try_pack(browse, follow, season, mode, submitted)
                continue
            for episode in wanted:
                if pack_season(episode) != season:
                    continue
                if len(submitted) >= cap or not self._is_downloaded(browse.tmdb_id):
                    return
                await self._try_episode(browse, follow, episode, submitted, numbering)

    async def _try_episode(
        self,
        browse: ShowBrowseResponse,
        follow: FollowState,
        episode: EpisodeState,
        submitted: list[str],
        numbering: ShowNumbering | None,
    ) -> None:
        """Searched by release code and absolute number; the job scope and the
        submission stay canonical."""
        season, number = release_code(episode)
        result = await self._torrent.pick_torrent(
            browse.title,
            season=season,
            episode=number,
            resolution=follow.resolution,
            min_seeders=int(config.follow_minimum_seeders),
            absolute=absolute_number(numbering, episode),
            prefer_multi_audio=follow.prefer_multi_audio,
            aired=episode.air_date,
            **_identity(browse),
        )
        if result is None:
            return
        code = episode_code(season, number)
        # The job keeps the canonical scope, like a manual download, so the
        # browse view and the next tick see the episode as queued.
        job = await self._submit(browse, result, season=episode.season, episode=episode.episode)
        if job.status is JobStatus.DISMISSED:
            return
        self._watchlist.record_submission(browse.tmdb_id, episode.season, episode.episode, job.id)
        self._log_submission(browse, code, job)
        submitted.append(code)

    async def _try_pack(
        self,
        browse: ShowBrowseResponse,
        follow: FollowState,
        season: int,
        mode: SeasonFollowMode,
        submitted: list[str],
    ) -> None:
        """One pack attempt with the profile the mode asks for. Found: one
        season job, a submission for every episode of the season, the row back
        to ``pack`` with the job. Missing: the row parks at ``pack_not_found``
        and the user is told."""
        profile = pack_profile(mode)
        code = season_code(season)
        result = await self._torrent.pick_torrent(
            browse.title,
            season=season,
            resolution=follow.resolution,
            min_seeders=profile.min_seeders,
            timeout_seconds=profile.timeout_seconds,
            prefer_multi_audio=follow.prefer_multi_audio,
            aired=_first_aired(browse, season),
            **_identity(browse),
        )
        if result is None and not self._is_downloaded(browse.tmdb_id):
            return
        if result is None:
            self._watchlist.set_season_mode(
                browse.tmdb_id, season, SeasonFollowMode.PACK_NOT_FOUND, tried=True
            )
            app_logger.info("Follow poll: %s %s: no season pack found", browse.title, code)
            if config.discord_notify_webhook_url:
                await post_discord(
                    config.discord_notify_webhook_url, pack_not_found_notice(browse.title, code)
                )
            return
        job = await self._submit(browse, result, season=season, episode=None)
        if job.status is JobStatus.DISMISSED:
            return
        for episode in season_episodes(browse, season):
            self._watchlist.record_submission(
                browse.tmdb_id, episode.season, episode.episode, job.id
            )
        self._watchlist.set_season_mode(
            browse.tmdb_id, season, SeasonFollowMode.PACK, tried=True, job_id=job.id
        )
        self._log_submission(browse, code, job)
        submitted.append(code)

    async def _submit(
        self,
        browse: ShowBrowseResponse,
        result: dict[str, Any],
        *,
        season: int,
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
        size = pick_size(result)
        if item is not None and not await self.limits.is_rest_kept(
            item,
            is_allowed=self._watchlist.is_rest_allowed(MediaType.SHOW, browse.tmdb_id),
            size_bytes=size,
        ):
            raise OverLimitError
        job = create_submitted_job(
            self._store,
            request,
            added_by=item.added_by.id if item is not None and item.added_by else None,
            size_bytes=size,
        )
        return await submit_job(
            job,
            request,
            store=self._store,
            torrent=self._torrent,
            takes_from_gone=True,
            is_wanted=lambda: self._is_downloaded(browse.tmdb_id),
        )

    def _log_submission(self, browse: ShowBrowseResponse, code: str, job: PipelineJob) -> None:
        app_logger.info("Follow poll: %s %s submitted as job %s", browse.title, code, job.id)

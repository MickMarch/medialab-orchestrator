"""Adding with one tap: answered as soon as it is written down, searched for behind it.

A movie or a show goes on the list, whose follow looks for it. A season or an episode
is a wish that ``QuickAdds`` looks for. See ``docs/specs/quiet-add.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING

from medialab_contracts import (
    BestDownloadRequest,
    CancelResult,
    EpisodeState,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    MediaType,
    MissReason,
    MovieFollowRequest,
    WatchlistAddRequest,
)

from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.adding import (
    as_may_be_asked,
    at_preferred,
    is_unfinished,
)
from medialab_orchestrator.services.best_download import download_best
from medialab_orchestrator.services.deletion import DeletionService
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.metadata import known_title
from medialab_orchestrator.services.shows import browse_show
from medialab_orchestrator.store import JobStatus, PipelineJob
from medialab_orchestrator.store.wishes import Wish, WishStore

if TYPE_CHECKING:
    from medialab_orchestrator.core.deps import AppContext

SEARCH_AGAIN_AFTER = timedelta(hours=6)
LOOK_EVERY_SECONDS = 60.0
"""For places that became free and searches that are due."""
REST_AFTER_FAILURE_SECONDS = 600.0
UNDO_WITHIN = timedelta(minutes=1)
"""Longer than the button is there: the tap and the undo both take a while."""
_THERE_ALREADY = frozenset({ErrorCode.ALREADY_DOWNLOADED, ErrorCode.COPY_IN_LIBRARY})


class QuickAdds:
    """Looks for what was asked for by itself, one after the other."""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self.wishes = WishStore(ctx.store)
        # Made by the loop, which it then belongs to.
        self._woken: asyncio.Event | None = None
        self._rests_until: dict[tuple[int, int, int | None], float] = {}

    def wake(self) -> None:
        if self._woken is not None:
            self._woken.set()

    async def run(self) -> None:
        run_in_background()
        self._woken = asyncio.Event()
        # What was asked for before a restart is looked for at once.
        self._woken.set()
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._woken.wait(), LOOK_EVERY_SECONDS)
            self._woken.clear()
            try:
                await self.look()
            except Exception as exc:  # noqa: BLE001 - the loop must go on
                app_logger.warning("What was added was not looked for: %s", exc)

    async def look(self) -> None:
        """Everything that is due, until nothing is: a season can become its episodes."""
        looked_at: set[tuple[int, int, int | None]] = set()
        while (wish := self._next(looked_at)) is not None:
            looked_at.add(wish[:3])
            try:
                async with self._ctx.follow_poller.turn(wish.tmdb_id):
                    await self._search(wish)
            except Exception as exc:  # noqa: BLE001 - one must not stop the others
                self._rests_until[wish[:3]] = monotonic() + REST_AFTER_FAILURE_SECONDS
                app_logger.warning("%s S%s E%s not looked for: %s", *wish[3:4], *wish[1:3], exc)
            self._ctx.coming_up.forget()

    def _next(self, looked_at: set[tuple[int, int, int | None]]) -> Wish | None:
        now = datetime.now(UTC)
        due = [
            wish
            for wish in self.wishes.all()
            if wish[:3] not in looked_at
            and self._rests_until.get(wish[:3], 0.0) <= monotonic()
            and (wish.searched_at is None or now - wish.searched_at >= SEARCH_AGAIN_AFTER)
        ]
        # What nobody has an answer about comes first.
        return min(due, key=lambda wish: wish.searched_at is not None, default=None)

    async def _search(self, wish: Wish) -> None:
        ctx = self._ctx
        show = await browse_show(
            wish.tmdb_id,
            torrent=ctx.torrent,
            jellyfin=ctx.jellyfin,
            store=ctx.store,
            watchlist=ctx.watchlist,
            is_library_required=True,
        )
        asked = [e for e in show.episodes if wish.covers(e.season, e.episode) and e.aired]
        missing = [e for e in asked if not e.in_library and e.queued_job_id is None]
        if not missing:
            self.wishes.drop(wish)
            return
        if wish.episode is None and len(missing) < len(asked):
            # The download of a whole season would bring the others again.
            self._split(wish, missing)
            return
        if await ctx.follow_poller.count_free(wish.tmdb_id) <= 0:
            return
        reasons: list[MissReason] = []
        try:
            result = await download_best(
                BestDownloadRequest(
                    media_type=MediaType.SHOW,
                    tmdb_id=wish.tmdb_id,
                    title=wish.title,
                    year=wish.year,
                    season=wish.season,
                    episode=wish.episode,
                ),
                store=ctx.store,
                watchlist=ctx.watchlist,
                torrent=ctx.torrent,
                copies=ctx.follow_poller.copies,
                limits=ctx.limits,
                owner_id=wish.owner_id,
                is_simple=wish.is_simple,
                on_miss=reasons.append,
            )
        except AppException as exc:
            if exc.code not in _THERE_ALREADY:
                raise
            self.wishes.drop(wish)
            return
        if result.job_id is not None or result.waits_for_admin:
            if not self.wishes.drop(wish):
                await self._call_off(wish, result.job_id)
        elif wish.episode is None:
            self._split(wish, missing)
        else:
            reason = MissReason.OTHER_QUALITY if result.offer else None
            self.wishes.missed(wish, reason or next(reversed(reasons), MissReason.NOT_LISTED))

    def _split(self, wish: Wish, missing: list[EpisodeState]) -> None:
        self.wishes.split(wish, [episode.episode for episode in missing])

    async def _call_off(self, wish: Wish, job_id: str | None) -> None:
        """It was undone while this searched."""
        ctx = self._ctx
        if job_id is not None:
            await _delete(ctx, ctx.store.get_job_by_id(job_id))
            return
        request = ctx.limits.requests.get(MediaType.SHOW, wish.tmdb_id, wish.season, wish.episode)
        if request is not None and request.owner_id == wish.owner_id:
            ctx.limits.requests.drop(request)


async def add(
    ctx: AppContext,
    asker: Asker,
    media_type: MediaType,
    tmdb_id: int,
    season: int | None,
    episode: int | None,
) -> None:
    """Idempotent: what was added already stays as it is."""
    if media_type is MediaType.SHOW and season is not None:
        title, year = await known_title(ctx.torrent, media_type, tmdb_id)
        wish = Wish(
            tmdb_id=tmdb_id,
            season=season,
            episode=episode,
            title=title,
            year=year,
            owner_id=asker.id,
            is_simple=not asker.is_admin,
            asked_at=datetime.now(UTC),
        )
        if not any(
            other.covers(season, episode) if episode is not None else other[:3] == wish[:3]
            for other in ctx.quick_adds.wishes.all(tmdb_id)
        ):
            ctx.quick_adds.wishes.ask([wish])
        ctx.quick_adds.wake()
    else:
        await _add_title(ctx, asker, media_type, tmdb_id)
    ctx.coming_up.forget()


async def _add_title(ctx: AppContext, asker: Asker, media_type: MediaType, tmdb_id: int) -> None:
    listed = ctx.watchlist.get(media_type, tmdb_id)
    options = (listed.movie or listed.follow) if listed is not None else None
    if options is not None and not options.paused:
        return
    if listed is None:
        detail = await ctx.torrent.title_detail(media_type, tmdb_id)
        ctx.watchlist.add(
            media_type,
            tmdb_id,
            WatchlistAddRequest(
                title=detail.title,
                year=detail.year,
                poster_path=detail.poster_path,
                overview=detail.overview,
            ),
            added_by=asker.id,
        )
    try:
        if media_type is MediaType.MOVIE:
            movie = MovieFollowRequest(level=FollowLevel.DOWNLOAD)
            movie = as_may_be_asked(ctx, asker, media_type, tmdb_id, movie)
            ctx.watchlist.follow_movie(tmdb_id, at_preferred(movie))
            ctx.follow_poller.movies.wake()
        else:
            # A show that has ended just gets no new episodes.
            show = FollowRequest(
                start=FollowStart(mode=FollowStartMode.BEGINNING), level=FollowLevel.DOWNLOAD
            )
            show = as_may_be_asked(ctx, asker, media_type, tmdb_id, show)
            ctx.watchlist.follow(tmdb_id, at_preferred(show))
            ctx.follow_poller.wake(tmdb_id)
    except Exception:
        if listed is None:
            ctx.watchlist.remove(media_type, tmdb_id)
        raise
    ctx.releases.wake()


async def undo(
    ctx: AppContext,
    asker: Asker,
    media_type: MediaType,
    tmdb_id: int,
    season: int | None,
    episode: int | None,
) -> CancelResult:
    """Take back what was just added, with the downloads that it started."""
    since = datetime.now(UTC) - UNDO_WITHIN

    def is_theirs(owner_id: str | None) -> bool:
        return asker.is_admin or owner_id == asker.id

    def is_meant(of_season: int | None, of_episode: int | None) -> bool:
        return season is None or (
            of_season == season and (episode is None or of_episode == episode)
        )

    is_removed = season is None and _take_off(ctx, asker, media_type, tmdb_id, since)
    if media_type is MediaType.SHOW and season is not None:
        for wish in ctx.quick_adds.wishes.all(tmdb_id):
            if (
                wish.asked_at >= since
                and is_theirs(wish.owner_id)
                and is_meant(wish.season, wish.episode)
            ):
                is_removed = ctx.quick_adds.wishes.drop(wish) or is_removed
        request = ctx.limits.requests.get(media_type, tmdb_id, season, episode)
        if request is not None and not request.is_listed and is_theirs(request.owner_id):
            ctx.limits.requests.drop(request)

    def is_going(job: PipelineJob) -> bool:
        return (
            is_unfinished(job)
            and is_theirs(job.added_by)
            and is_meant(job.season, job.episode)
            and datetime.fromisoformat(job.created_at) >= since
        )

    downloads = 0
    for job in ctx.store.list_jobs_for_title(media_type, tmdb_id):
        if is_going(job) and (await _delete(ctx, job)).status is JobStatus.DELETED:
            ctx.watchlist.ignore_submission_for_job(job.id)
            downloads += 1
    ctx.coming_up.forget()
    return CancelResult(is_removed=is_removed, downloads=downloads)


def _take_off(
    ctx: AppContext, asker: Asker, media_type: MediaType, tmdb_id: int, since: datetime
) -> bool:
    item = ctx.watchlist.get(media_type, tmdb_id)
    if item is None:
        return False
    if not ctx.household.may_change(asker, media_type, tmdb_id):
        raise ctx.household.not_yours(media_type, tmdb_id)
    if item.added_at >= since.replace(microsecond=0):
        ctx.watchlist.remove(media_type, tmdb_id)
    else:
        # It was there for its news before.
        ctx.watchlist.set_paused(media_type, tmdb_id, True)
    ctx.limits.requests.drop_listed(media_type, tmdb_id)
    return True


async def _delete(ctx: AppContext, job: PipelineJob) -> PipelineJob:
    deletion = DeletionService(
        store=ctx.store, torrent_client=ctx.torrent, jellyfin_client=ctx.jellyfin
    )
    return await deletion.execute(job, only_if=is_unfinished)

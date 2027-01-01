"""Adding with one tap: answered as soon as it is written down, searched for behind it.

A movie or a show goes on the list, whose follow looks for it. A season or an episode
is a wish that ``QuickAdds`` looks for. See ``docs/specs/quiet-add.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING

from fastapi import status as fastapi_status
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
    QuickAddResult,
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
from medialab_orchestrator.services.shows import browse_show, queued_job_id, running_job_ids
from medialab_orchestrator.store import JobStatus, PipelineJob
from medialab_orchestrator.store.wishes import Wish, WishStore

if TYPE_CHECKING:
    from medialab_orchestrator.core.deps import AppContext

SEARCH_AGAIN_AFTER = timedelta(hours=6)
LOOK_EVERY_SECONDS = 60.0
"""For places that became free and searches that are due."""
REST_AFTER_FAILURE_SECONDS = 600.0
REST_AFTER_REFUSAL_SECONDS = SEARCH_AGAIN_AFTER.total_seconds()
"""A refused download needs attention, and each try of the show would leave one more."""
UNDO_WITHIN = timedelta(minutes=1)
"""Longer than the button is there: the tap and the undo both take a while."""
_Rest = tuple[int, int | None, int | None]
_Scope = tuple[int | None, int | None]
"""Season and episode, each ``None`` for all of them."""
_ScopeKey = tuple[MediaType, int, int | None, int | None]
_THERE_ALREADY = frozenset({ErrorCode.ALREADY_DOWNLOADED, ErrorCode.COPY_IN_LIBRARY})


@dataclass(frozen=True)
class Receipt:
    """What one tap added, for its undo."""

    at: datetime
    there: frozenset[_Scope]
    """What of the title was asked for before."""


class QuickAdds:
    """Looks for what was asked for by itself, one after the other."""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self.wishes = WishStore(ctx.store)
        # Made by the loop, which it then belongs to.
        self._woken: asyncio.Event | None = None
        self._rests_until: dict[_Rest, float] = {}
        """Of a wish after a failure, and of a whole show after a refusal."""
        self.receipts: dict[tuple[str | None, _ScopeKey], Receipt] = {}
        """By person and what they added, for a minute."""

    def wake(self, tmdb_id: int) -> None:
        self._rests_until = {k: until for k, until in self._rests_until.items() if k[0] != tmdb_id}
        if self._woken is not None:
            self._woken.set()

    def note(self, asker: Asker, scope: _ScopeKey, receipt: Receipt) -> None:
        self.forget_old_receipts()
        self.receipts[asker.id, scope] = receipt

    def forget_old_receipts(self) -> None:
        since = datetime.now(UTC) - UNDO_WITHIN
        self.receipts = {key: kept for key, kept in self.receipts.items() if kept.at >= since}

    def forget_receipts(self, media_type: MediaType, tmdb_id: int, owner_id: str | None) -> None:
        """Of a title that was cancelled, by one person or for everybody."""
        self.receipts = {
            (who, scope): kept
            for (who, scope), kept in self.receipts.items()
            if scope[:2] != (media_type, tmdb_id) or owner_id not in (None, who)
        }

    def take_receipt(self, asker: Asker, scope: _ScopeKey) -> Receipt | None:
        """What was added with it, or became of it, does not count as there before
        another tap anymore."""
        self.forget_old_receipts()
        taken = self.receipts.pop((asker.id, scope), None)
        if taken is not None:
            self.receipts = {
                (who, other): replace(
                    kept,
                    there=frozenset(
                        part
                        for part in kept.there
                        if part in taken.there or not _covers(scope[2:], *part)
                    ),
                )
                if who == asker.id and other[:2] == scope[:2]
                else kept
                for (who, other), kept in self.receipts.items()
            }
        return taken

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
        """Everything that is due, until nothing is: a season can become its episodes.
        A show that has as many downloads going as it may waits for the next look."""
        looked_at: set[tuple[int, int, int | None]] = set()
        full: set[int] = set()
        while (wish := self._next(looked_at, full)) is not None:
            looked_at.add(wish[:3])
            try:
                async with self._ctx.follow_poller.turn(wish.tmdb_id):
                    free = await self._ctx.follow_poller.count_free(wish.tmdb_id, is_regular=False)
                    if free <= 0:
                        full.add(wish.tmdb_id)
                        continue
                    await self._search(wish)
            except Exception as exc:  # noqa: BLE001 - one must not stop the others
                self._rests_until[wish[:3]] = monotonic() + REST_AFTER_FAILURE_SECONDS
                app_logger.warning("%s S%s E%s not looked for: %s", wish.title, *wish[1:3], exc)
            self._ctx.coming_up.forget()

    def _is_resting(self, wish: Wish) -> bool:
        keys: tuple[_Rest, ...] = (wish[:3], (wish.tmdb_id, None, None))
        return any(self._rests_until.get(key, 0.0) > monotonic() for key in keys)

    def _next(self, looked_at: set[tuple[int, int, int | None]], full: set[int]) -> Wish | None:
        now = datetime.now(UTC)
        due = [
            wish
            for wish in self.wishes.all()
            if wish[:3] not in looked_at
            and wish.tmdb_id not in full
            and not self._is_resting(wish)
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
        listed = [e for e in show.episodes if wish.covers(e.season, e.episode)]
        asked = [e for e in listed if e.aired]
        if listed and not asked:
            # Looked at again until it is out.
            self.wishes.missed(wish, None)
            return
        missing = [e for e in asked if not e.in_library and e.queued_job_id is None]
        if not missing:
            self.wishes.drop(wish)
            return
        if wish.episode is None and len(missing) < len(asked):
            # The download of a whole season would bring the others again.
            self._split(wish, missing)
            return

        def is_wanted(own: PipelineJob) -> bool:
            """Somebody can have started it, or called it off, during the search."""
            jobs = ctx.store.list_jobs_for_title(MediaType.SHOW, wish.tmdb_id)
            others = [job for job in jobs if job.id != own.id]
            return any(w[:3] == wish[:3] for w in self.wishes.all(wish.tmdb_id)) and not any(
                queued_job_id(others, episode) for episode in missing
            )

        before = {job.id for job in self._refused(wish)}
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
                is_wanted=is_wanted,
            )
        except AppException as exc:
            if any(job.id not in before for job in self._refused(wish)):
                # That item has it from here on, with its own ways to go on. What is
                # wrong with one release says nothing about the next.
                if exc.status_code != fastapi_status.HTTP_409_CONFLICT:
                    self._rests_until[wish.tmdb_id, None, None] = (
                        monotonic() + REST_AFTER_REFUSAL_SECONDS
                    )
            elif exc.code not in _THERE_ALREADY:
                raise
            self.wishes.drop(wish)
            return
        if (
            result.job_id is not None
            and ctx.store.get_job_by_id(result.job_id).status is JobStatus.DISMISSED
        ):
            # Part of it is on its way otherwise; the next look sees what is left.
            return
        if result.job_id is not None or result.waits_for_admin:
            if not self.wishes.drop(wish):
                await self._call_off(wish, result.job_id)
        elif wish.episode is None:
            self._split(wish, missing)
        else:
            reason = MissReason.OTHER_QUALITY if result.offer else None
            self.wishes.missed(wish, reason or next(reversed(reasons), MissReason.NOT_LISTED))

    def _refused(self, wish: Wish) -> list[PipelineJob]:
        """The downloads of this scope that wait for somebody."""
        return [
            job
            for job in self._ctx.store.list_jobs_for_title(MediaType.SHOW, wish.tmdb_id)
            if job.status is JobStatus.NEEDS_ATTENTION
            and (job.season, job.episode) == (wish.season, wish.episode)
        ]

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
) -> QuickAddResult:
    """Idempotent: what was added already stays as it is, and is not theirs to undo."""
    now = datetime.now(UTC)
    there = _asked_for(ctx, asker, media_type, tmdb_id)
    if media_type is MediaType.SHOW and season is not None:
        is_new = await _add_wish(ctx, asker, tmdb_id, season, episode, now)
        # It can have been on its way without a wish.
        can_undo = is_new and not any(_covers(scope, season, episode) for scope in there)
    else:
        can_undo = await _add_title(ctx, asker, media_type, tmdb_id)
    if can_undo:
        receipt = Receipt(at=now, there=there)
        ctx.quick_adds.note(asker, (media_type, tmdb_id, season, episode), receipt)
    ctx.coming_up.forget()
    return QuickAddResult(can_undo=can_undo)


def _asked_for(
    ctx: AppContext, asker: Asker, media_type: MediaType, tmdb_id: int
) -> frozenset[_Scope]:
    """Single downloads of a title: all that are going, and what this person waits for."""
    jobs = ctx.store.list_jobs_for_title(media_type, tmdb_id)
    # A stuck one brings nothing, so adding its episode again starts another.
    running = running_job_ids(jobs)
    going = {(job.season, job.episode) for job in jobs if job.id in running}
    waiting = {
        (request.season, request.episode)
        for request in ctx.limits.requests.all()
        if (request.media_type, request.tmdb_id, request.owner_id)
        == (media_type, tmdb_id, asker.id)
        and not request.is_listed
    }
    wished = {
        (wish.season, wish.episode)
        for wish in (ctx.quick_adds.wishes.all(tmdb_id) if media_type is MediaType.SHOW else [])
        if wish.owner_id == asker.id
    }
    return frozenset(going | waiting | wished)


async def _add_wish(
    ctx: AppContext,
    asker: Asker,
    tmdb_id: int,
    season: int,
    episode: int | None,
    now: datetime,
) -> bool:
    title, year = await known_title(ctx.torrent, MediaType.SHOW, tmdb_id)
    wish = Wish(
        tmdb_id=tmdb_id,
        season=season,
        episode=episode,
        title=title,
        year=year,
        owner_id=asker.id,
        is_simple=not asker.is_admin,
        asked_at=now,
    )
    known = ctx.quick_adds.wishes.all(tmdb_id)
    is_known = any(
        other[:3] == wish[:3] or (episode is not None and other.covers(season, episode))
        for other in known
    )
    if not is_known or any(other[:3] == wish[:3] for other in known):
        ctx.quick_adds.wishes.ask([wish])
    ctx.quick_adds.wake(tmdb_id)
    return not is_known


async def _add_title(ctx: AppContext, asker: Asker, media_type: MediaType, tmdb_id: int) -> bool:
    """Whether it was not on the list before."""
    listed = ctx.watchlist.get(media_type, tmdb_id)
    options = (listed.movie or listed.follow) if listed is not None else None
    if options is not None and not options.paused:
        return False
    if listed is None:
        detail = await ctx.torrent.title_detail(media_type, tmdb_id)
        added = ctx.watchlist.add(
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
        if added.movie or added.follow:
            # Somebody else was faster.
            return False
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
            running = running_job_ids(ctx.store.list_jobs_for_title(media_type, tmdb_id))
            ctx.watchlist.follow(tmdb_id, at_preferred(show), running_jobs=running)
            ctx.follow_poller.wake(tmdb_id)
    except Exception:
        if listed is None:
            ctx.watchlist.remove(media_type, tmdb_id)
        raise
    ctx.releases.wake()
    return listed is None


async def undo(
    ctx: AppContext,
    asker: Asker,
    media_type: MediaType,
    tmdb_id: int,
    season: int | None,
    episode: int | None,
) -> CancelResult:
    """Take back what the asker's own tap just added, with the downloads that it
    started. What was there before it, and what another tap added, stays."""
    scope: _ScopeKey = (media_type, tmdb_id, season, episode)
    receipt = ctx.quick_adds.take_receipt(asker, scope)
    if receipt is None:
        return CancelResult()
    # What was asked for before or after by itself has its own undo.
    spared = receipt.there | {
        other[2:]
        for owner_id, other in ctx.quick_adds.receipts
        if owner_id == asker.id
        and other[:2] == scope[:2]
        and _covers((season, episode), *other[2:])
    }

    def is_meant(of_season: int | None, of_episode: int | None) -> bool:
        return _covers((season, episode), of_season, of_episode) and not any(
            _covers(other, of_season, of_episode) for other in spared
        )

    is_removed = False
    if season is None:
        item = ctx.watchlist.get(media_type, tmdb_id)
        if item is not None and (item.added_by.id if item.added_by else None) == asker.id:
            ctx.watchlist.remove(media_type, tmdb_id)
            ctx.limits.requests.drop_listed(media_type, tmdb_id)
            is_removed = True
    else:
        for wish in ctx.quick_adds.wishes.all(tmdb_id):
            if wish.owner_id == asker.id and is_meant(wish.season, wish.episode):
                is_removed = ctx.quick_adds.wishes.drop(wish) or is_removed
        for request in ctx.limits.requests.all():
            if (
                (request.media_type, request.tmdb_id) == scope[:2]
                and not request.is_listed
                and request.owner_id == asker.id
                and is_meant(request.season, request.episode)
            ):
                is_removed = ctx.limits.requests.drop(request) or is_removed

    downloads = 0
    for job in ctx.store.list_jobs_for_title(media_type, tmdb_id):
        if (
            is_unfinished(job)
            and job.added_by == asker.id
            and is_meant(job.season, job.episode)
            # Kept to the second.
            and datetime.fromisoformat(job.created_at) >= receipt.at.replace(microsecond=0)
            and (await _delete(ctx, job)).status is JobStatus.DELETED
        ):
            ctx.watchlist.ignore_submission_for_job(job.id)
            downloads += 1
    ctx.coming_up.forget()
    return CancelResult(is_removed=is_removed, downloads=downloads)


def _covers(scope: _Scope, season: int | None, episode: int | None) -> bool:
    return scope[0] in (None, season) and scope[1] in (None, episode)


async def _delete(ctx: AppContext, job: PipelineJob) -> PipelineJob:
    deletion = DeletionService(
        store=ctx.store, torrent_client=ctx.torrent, jellyfin_client=ctx.jellyfin
    )
    return await deletion.execute(job, only_if=is_unfinished)

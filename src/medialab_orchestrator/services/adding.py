"""Calling off what was added, and an admin's answer about what is over a limit."""

from __future__ import annotations

from fastapi import status as fastapi_status
from medialab_contracts import (
    BestDownloadRequest,
    CancelResult,
    FollowLevel,
    FollowRequest,
    MediaType,
    MovieFollowRequest,
    OverLimitDecision,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.deps import AppContext
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services.best_download import download_best
from medialab_orchestrator.services.deletion import DeletionService
from medialab_orchestrator.services.household import Asker, admin_only
from medialab_orchestrator.store import JobStatus, PipelineJob
from medialab_orchestrator.store.limit_requests import LimitRequest

_NOT_THERE_YET = frozenset(
    {
        JobStatus.DOWNLOAD_SUBMITTED,
        JobStatus.DOWNLOADING,
        JobStatus.FAILED,
        JobStatus.NEEDS_ATTENTION,
    }
)


def is_unfinished(job: PipelineJob) -> bool:
    """Nothing of it is in the library, or on its way there."""
    return job.status in _NOT_THERE_YET and not job.placed_paths and job.rename_plan is None


def at_preferred[T: (FollowRequest, MovieFollowRequest)](payload: T) -> T:
    """The suite's preferred resolution, unless the request names one."""
    if "resolution" in payload.model_fields_set:
        return payload
    return payload.model_copy(update={"resolution": config.preferred_resolution})


def as_may_be_asked[T: (FollowRequest, MovieFollowRequest)](
    ctx: AppContext, asker: Asker, media_type: MediaType, tmdb_id: int, payload: T
) -> T:
    """Somebody adds the title, or changes how. It belongs to whoever was first to
    really add it, so one that is only on the list for news can be taken over. A
    general user chooses no resolution, and news without the title is for admins."""
    if not asker.is_admin and payload.level is FollowLevel.UPDATES:
        raise admin_only()
    item = ctx.watchlist.get(media_type, tmdb_id)
    if item is None:
        return payload
    options = item.movie or item.follow
    is_added = options is not None and not options.paused
    if not asker.is_admin:
        if is_added and not ctx.household.may_change(asker, media_type, tmdb_id):
            raise ctx.household.not_yours(media_type, tmdb_id)
        resolution = options.resolution if options is not None else config.preferred_resolution
        payload = payload.model_copy(
            update={"level": FollowLevel.DOWNLOAD, "resolution": resolution}
        )
    is_other = item.added_by is None or (not asker.is_admin and item.added_by.id != asker.id)
    if not is_added and is_other and asker.id is not None:
        ctx.watchlist.claim(media_type, tmdb_id, asker.id)
    return payload


async def cancel(
    ctx: AppContext, asker: Asker, media_type: MediaType, tmdb_id: int
) -> CancelResult:
    """Take the title off the list and delete its unfinished downloads, for a
    general user only their own. Somebody else's title stays on the list. What is
    in the library stays."""

    def is_going(job: PipelineJob) -> bool:
        return is_unfinished(job) and (asker.is_admin or job.added_by == asker.id)

    going = [job for job in ctx.store.list_jobs_for_title(media_type, tmdb_id) if is_going(job)]
    wishes = [
        wish
        for wish in (ctx.quick_adds.wishes.all(tmdb_id) if media_type is MediaType.SHOW else [])
        if asker.is_admin or wish.owner_id == asker.id
    ]
    is_listed = ctx.watchlist.get(media_type, tmdb_id) is not None
    is_removed = is_listed and ctx.household.may_change(asker, media_type, tmdb_id)
    if is_listed and not is_removed:
        asked = ctx.limits.requests.all()
        if not (going or wishes) and not any(
            (r.media_type, r.tmdb_id, r.owner_id) == (media_type, tmdb_id, asker.id) for r in asked
        ):
            raise ctx.household.not_yours(media_type, tmdb_id)
    if is_removed:
        # First, so that nothing new starts.
        ctx.watchlist.remove(media_type, tmdb_id)
    for wish in wishes:
        is_removed = ctx.quick_adds.wishes.drop(wish) or is_removed
    whose = None if asker.is_admin else asker.id
    ctx.limits.requests.drop_title(media_type, tmdb_id, whose)
    ctx.quick_adds.forget_receipts(media_type, tmdb_id, whose)
    deletion = DeletionService(
        store=ctx.store, torrent_client=ctx.torrent, jellyfin_client=ctx.jellyfin
    )
    downloads = 0
    for job in going:
        after = await deletion.execute(job, only_if=is_going)
        if after.status is not JobStatus.DELETED:
            continue
        ctx.watchlist.ignore_submission_for_job(job.id)
        downloads += 1
    return CancelResult(is_removed=is_removed, downloads=downloads)


async def decide_over_limit(
    ctx: AppContext, media_type: MediaType, tmdb_id: int, decision: OverLimitDecision
) -> None:
    request = ctx.limits.requests.get(media_type, tmdb_id, decision.season, decision.episode)
    if request is None:
        raise _conflict("Already taken care of.")
    if request.is_listed:
        _decide_rest(ctx, request, is_allowed=decision.is_allowed)
    elif decision.is_allowed:
        await _download(ctx, request)
    ctx.limits.requests.drop(request)


def _decide_rest(ctx: AppContext, request: LimitRequest, *, is_allowed: bool) -> None:
    if ctx.watchlist.get(request.media_type, request.tmdb_id) is None:
        return
    if not is_allowed:
        # Still on the list, for news.
        ctx.watchlist.set_paused(request.media_type, request.tmdb_id, True)
        return
    ctx.watchlist.allow_rest(request.media_type, request.tmdb_id)
    if request.media_type is MediaType.MOVIE:
        ctx.follow_poller.movies.wake()
    else:
        ctx.follow_poller.wake(request.tmdb_id)


async def _download(ctx: AppContext, request: LimitRequest) -> None:
    # Taken first: a second press finds nothing, and does not download it again.
    if not ctx.limits.requests.drop(request):
        raise _conflict("Already taken care of.")
    try:
        result = await download_best(
            BestDownloadRequest(
                media_type=request.media_type,
                tmdb_id=request.tmdb_id,
                title=request.title,
                year=request.year,
                season=request.season,
                episode=request.episode,
            ),
            store=ctx.store,
            watchlist=ctx.watchlist,
            torrent=ctx.torrent,
            copies=ctx.follow_poller.copies,
            limits=ctx.limits,
            owner_id=request.owner_id,
            is_simple=True,
            is_allowed=True,
        )
    except Exception:
        ctx.limits.requests.ask(request)
        raise
    if result.job_id is None:
        ctx.limits.requests.ask(request)
        raise _conflict("No good copy can be found right now. Try again later.")


def _conflict(detail: str) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT, code=ErrorCode.INVALID_INPUT, detail=detail
    )

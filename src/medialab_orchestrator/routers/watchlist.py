"""Watchlist router: one shared list of the shows and movies that are
followed. PUT and DELETE are idempotent; a movie leaves the list once it is
in the library (see ``services/movies.py``). A follow needs the row first: the UI
adds, then follows, two calls."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi import status as fastapi_status
from medialab_contracts import (
    FollowLevel,
    FollowRequest,
    MediaType,
    MovieFollowRequest,
    MovieReleaseState,
    SeasonDecisionRequest,
    SeasonFollowMode,
    SeasonFollowState,
    UpcomingResponse,
    WatchlistAddRequest,
    WatchlistItem,
    WatchlistKind,
    WatchlistResponse,
)

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, RATE_LIMIT_SEARCH, limiter
from medialab_orchestrator.schemas.errors import ErrorResponse
from medialab_orchestrator.schemas.watchlist import FollowCheckResponse, FollowedShowResponse
from medialab_orchestrator.services.discover import annotate_watchlist
from medialab_orchestrator.services.follow import annotate_follow
from medialab_orchestrator.services.household import Asker, admin_only
from medialab_orchestrator.services.metadata import known_title
from medialab_orchestrator.services.movies import release_state, retry, with_stage
from medialab_orchestrator.services.release_news import level_of
from medialab_orchestrator.services.shows import browse_show, running_job_ids
from medialab_orchestrator.store import WatchlistItemNotFoundError

router = APIRouter(prefix="/watchlist", tags=["Watchlist"])

_WATCHLIST_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse, "description": "Missing or invalid API key."},
    422: {"model": ErrorResponse, "description": "Invalid media type, id or body."},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded."},
}

_FOLLOW_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_WATCHLIST_ERROR_RESPONSES,
    404: {"model": ErrorResponse, "description": "The show is not on the watchlist."},
    422: {"model": ErrorResponse, "description": "Only a show can be followed; invalid body."},
}

_FOLLOWED_SHOW_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_FOLLOW_ERROR_RESPONSES,
    404: {"model": ErrorResponse, "description": "The show is not followed."},
    502: {"model": ErrorResponse, "description": "Downstream worker unavailable."},
    503: {"model": ErrorResponse, "description": "TMDB unavailable (TMDB_UNAVAILABLE)."},
}


def _require_show(media_type: MediaType) -> None:
    if media_type is not MediaType.SHOW:
        raise AppException(
            status_code=fastapi_status.HTTP_422_UNPROCESSABLE_CONTENT,
            code=ErrorCode.INVALID_INPUT,
            detail="Only a show can be followed.",
        )


def _not_found(exc: WatchlistItemNotFoundError) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_404_NOT_FOUND,
        code=ErrorCode.WATCHLIST_ITEM_NOT_FOUND,
        detail=str(exc),
    )


@router.get(
    "",
    response_model=WatchlistResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Every watchlist item, newest first, with library flags.",
    responses=_WATCHLIST_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_watchlist(
    request: Request,
    media_type: MediaType | None = None,
    kind: WatchlistKind | None = None,
    ctx: AppContext = Depends(get_context),
) -> WatchlistResponse:
    return WatchlistResponse(items=await _all_shown(ctx, ctx.watchlist.list(media_type, kind)))


@router.get(
    "/upcoming",
    response_model=UpcomingResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="The release dates ahead of everything followed, as last read.",
    responses=_WATCHLIST_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def upcoming(request: Request, ctx: AppContext = Depends(get_context)) -> UpcomingResponse:
    return ctx.releases.upcoming()


@router.get(
    "/movie/{tmdb_id}/release",
    response_model=MovieReleaseState,
    status_code=fastapi_status.HTTP_200_OK,
    summary="When a movie is out, and whether it is in cinemas or out at home now.",
    responses=_FOLLOWED_SHOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def movie_release(
    request: Request, tmdb_id: int, ctx: AppContext = Depends(get_context)
) -> MovieReleaseState:
    return release_state(await ctx.torrent.movie_availability(tmdb_id))


@router.put(
    "/{media_type}/{tmdb_id}",
    response_model=WatchlistItem,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Add a title. Idempotent; a repeat keeps the original added_at and any follow.",
    responses=_WATCHLIST_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def add_to_watchlist(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    payload: WatchlistAddRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> WatchlistItem:
    listed = ctx.watchlist.get(media_type, tmdb_id)
    if listed is None and not asker.is_admin:
        title, year = await known_title(ctx.torrent, media_type, tmdb_id)
        payload = payload.model_copy(update={"title": title, "year": str(year) if year else None})
        # Somebody else can have added it meanwhile.
        listed = ctx.watchlist.get(media_type, tmdb_id)
    if listed is None or asker.is_admin:
        listed = ctx.watchlist.add(media_type, tmdb_id, payload, added_by=asker.id)
    [shown] = ctx.household.dressed([listed])
    return shown


@router.delete(
    "/{media_type}/{tmdb_id}",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Remove a title. Idempotent; 204 even when absent.",
    responses=_WATCHLIST_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def remove_from_watchlist(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> Response:
    ctx.watchlist.remove(media_type, tmdb_id)
    ctx.limits.requests.drop_listed(media_type, tmdb_id)
    return Response(status_code=fastapi_status.HTTP_204_NO_CONTENT)


@router.put(
    "/movie/{tmdb_id}/follow",
    response_model=WatchlistItem,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Follow a listed movie, or change its options; without a level it keeps its own.",
    responses=_FOLLOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def follow_movie(
    request: Request,
    tmdb_id: int,
    payload: MovieFollowRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> WatchlistItem:
    payload = _as_may_be_asked(ctx, asker, MediaType.MOVIE, tmdb_id, payload)
    try:
        item = ctx.watchlist.follow_movie(tmdb_id, _at_preferred(payload))
    except WatchlistItemNotFoundError as exc:
        raise _not_found(exc) from exc
    ctx.releases.wake()
    return await _searched_soon(ctx, item)


@router.put(
    "/{media_type}/{tmdb_id}/follow",
    response_model=WatchlistItem,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Follow a listed show from a start point. Idempotent.",
    responses=_FOLLOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def follow_show(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    payload: FollowRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> WatchlistItem:
    _require_show(media_type)
    payload = _as_may_be_asked(ctx, asker, media_type, tmdb_id, payload)
    try:
        running = running_job_ids(ctx.store.list_jobs_for_title(media_type, tmdb_id))
        item = ctx.watchlist.follow(tmdb_id, _at_preferred(payload), running_jobs=running)
    except WatchlistItemNotFoundError as exc:
        raise _not_found(exc) from exc
    ctx.releases.wake()
    return await _searched_soon(ctx, item)


@router.delete(
    "/{media_type}/{tmdb_id}/follow",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Stop: takes the title off the list, as deleting it does. Idempotent.",
    responses=_WATCHLIST_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def unfollow(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> Response:
    ctx.watchlist.remove(media_type, tmdb_id)
    ctx.limits.requests.drop_listed(media_type, tmdb_id)
    return Response(status_code=fastapi_status.HTTP_204_NO_CONTENT)


@router.post(
    "/movie/resume-all",
    response_model=WatchlistResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Download every movie with updates only.",
    responses=_WATCHLIST_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def resume_all_movies(
    request: Request, ctx: AppContext = Depends(get_context)
) -> WatchlistResponse:
    ctx.watchlist.resume_movies()
    ctx.follow_poller.movies.wake()
    return WatchlistResponse(items=await _all_shown(ctx, ctx.watchlist.list(MediaType.MOVIE)))


@router.post(
    "/movie/{tmdb_id}/retry",
    response_model=WatchlistItem,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Search again for a movie whose download failed or was deleted.",
    responses=_FOLLOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def retry_movie(
    request: Request, tmdb_id: int, ctx: AppContext = Depends(get_context)
) -> WatchlistItem:
    try:
        item = retry(ctx.watchlist, ctx.store, tmdb_id)
    except WatchlistItemNotFoundError as exc:
        raise _not_found(exc) from exc
    return await _searched_soon(ctx, item)


@router.post(
    "/{media_type}/{tmdb_id}/follow/pause",
    response_model=WatchlistItem,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Updates only: follow the title without downloading it.",
    responses=_FOLLOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def pause_follow(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> WatchlistItem:
    item = _set_paused(ctx, media_type, tmdb_id, paused=True)
    ctx.limits.requests.drop_listed(media_type, tmdb_id)
    return await _shown(ctx, item)


@router.post(
    "/{media_type}/{tmdb_id}/follow/resume",
    response_model=WatchlistItem,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Download a title that had updates only.",
    responses=_FOLLOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def resume_follow(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> WatchlistItem:
    return await _searched_soon(ctx, _set_paused(ctx, media_type, tmdb_id, paused=False))


def _at_preferred[T: (FollowRequest, MovieFollowRequest)](payload: T) -> T:
    """The suite's preferred resolution, unless the request names one."""
    if "resolution" in payload.model_fields_set:
        return payload
    return payload.model_copy(update={"resolution": config.preferred_resolution})


def _as_may_be_asked[T: (FollowRequest, MovieFollowRequest)](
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


async def _searched_soon(ctx: AppContext, item: WatchlistItem) -> WatchlistItem:
    if item.media_type is MediaType.MOVIE:
        ctx.follow_poller.movies.wake()
    else:
        ctx.follow_poller.wake(item.tmdb_id)
    return await _shown(ctx, item)


async def _shown(ctx: AppContext, item: WatchlistItem) -> WatchlistItem:
    """The item as the list shows it: a card is drawn again from this."""
    [shown] = await _all_shown(ctx, [item])
    return shown


async def _all_shown(ctx: AppContext, items: list[WatchlistItem]) -> list[WatchlistItem]:
    staged = [with_stage(item, ctx.watchlist, ctx.store) for item in items]
    return ctx.household.dressed(
        await annotate_watchlist(ctx.releases.with_release(staged), ctx.jellyfin)
    )


def _set_paused(
    ctx: AppContext, media_type: MediaType, tmdb_id: int, *, paused: bool
) -> WatchlistItem:
    try:
        return ctx.watchlist.set_paused(media_type, tmdb_id, paused)
    except WatchlistItemNotFoundError as exc:
        raise _not_found(exc) from exc


def _require_followed(ctx: AppContext, media_type: MediaType, tmdb_id: int) -> WatchlistItem:
    _require_show(media_type)
    item = ctx.watchlist.get(MediaType.SHOW, tmdb_id)
    if item is None or item.follow is None:
        raise AppException(
            status_code=fastapi_status.HTTP_404_NOT_FOUND,
            code=ErrorCode.WATCHLIST_ITEM_NOT_FOUND,
            detail=f"Show {tmdb_id} is not followed.",
        )
    return item


@router.get(
    "/{media_type}/{tmdb_id}/episodes",
    response_model=FollowedShowResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="A followed show's episodes with what the follow submitted and still wants, "
    "and the per-season pack state.",
    responses=_FOLLOWED_SHOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_SEARCH)
async def followed_show_episodes(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> FollowedShowResponse:
    item = _require_followed(ctx, media_type, tmdb_id)
    assert item.follow is not None
    browse = await browse_show(
        tmdb_id,
        torrent=ctx.torrent,
        jellyfin=ctx.jellyfin,
        store=ctx.store,
        watchlist=ctx.watchlist,
    )
    annotated = annotate_follow(
        browse,
        item.follow,
        ctx.watchlist.submissions(tmdb_id),
        now=datetime.now(UTC),
        delay_hours=int(config.follow_delay_hours),
    )
    return FollowedShowResponse(
        **annotated.model_dump(), seasons_follow=list(ctx.watchlist.season_states(tmdb_id).values())
    )


@router.post(
    "/{media_type}/{tmdb_id}/seasons/{season}/decision",
    response_model=SeasonFollowState,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Choose how a season whose pack was not found continues: retry longer, "
    "retry with fewer seeders, the standard pack again, or episode by episode.",
    responses={
        **_FOLLOWED_SHOW_ERROR_RESPONSES,
        409: {"model": ErrorResponse, "description": "The season is not waiting for a decision."},
    },
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def decide_season(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    season: int,
    payload: SeasonDecisionRequest,
    ctx: AppContext = Depends(get_context),
) -> SeasonFollowState:
    _require_followed(ctx, media_type, tmdb_id)
    current = ctx.watchlist.season_state(tmdb_id, season)
    if current is None or current.mode is not SeasonFollowMode.PACK_NOT_FOUND:
        raise AppException(
            status_code=fastapi_status.HTTP_409_CONFLICT,
            code=ErrorCode.INVALID_INPUT,
            detail=f"Season {season} of show {tmdb_id} is not waiting for a decision.",
        )
    state = ctx.watchlist.set_season_mode(tmdb_id, season, payload.mode)
    ctx.follow_poller.wake(tmdb_id)
    return state


@router.delete(
    "/{media_type}/{tmdb_id}/episodes/{season}/{episode}/submission",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Retry: forget the submission and check the show again.",
    responses=_FOLLOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def clear_episode_submission(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    season: int,
    episode: int,
    ctx: AppContext = Depends(get_context),
) -> Response:
    _require_show(media_type)
    ctx.watchlist.clear_submission(tmdb_id, season, episode)
    ctx.follow_poller.wake(tmdb_id)
    return Response(status_code=fastapi_status.HTTP_204_NO_CONTENT)


@router.post(
    "/{media_type}/{tmdb_id}/follow/check",
    response_model=FollowCheckResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Search for this title now; updates only never submits.",
    responses=_FOLLOWED_SHOW_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def check_follow(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> FollowCheckResponse:
    if media_type is MediaType.MOVIE:
        listed = ctx.watchlist.get(MediaType.MOVIE, tmdb_id)
        if listed is None or listed.movie is None:
            raise _not_found(WatchlistItemNotFoundError(f"Movie {tmdb_id} is not on the list."))
        if level_of(listed) is FollowLevel.UPDATES:
            return FollowCheckResponse(submitted=[])
        return FollowCheckResponse(submitted=await ctx.follow_poller.movies.check(tmdb_id))
    item = _require_followed(ctx, media_type, tmdb_id)
    if level_of(item) is FollowLevel.UPDATES:
        return FollowCheckResponse(submitted=[])
    return FollowCheckResponse(submitted=await ctx.follow_poller.check_show(item))

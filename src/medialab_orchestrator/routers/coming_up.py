"""Coming Up router: when everything that was added can be watched."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi import status as fastapi_status
from medialab_contracts import (
    CancelResult,
    ComingUpCard,
    ComingUpResponse,
    MediaType,
    QuickAddResult,
)

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_COMING_UP, RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.adding import cancel
from medialab_orchestrator.services.attention_items import items_for
from medialab_orchestrator.services.coming_up import GoingOn, page_for, status_for
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.quick_add import add, undo

router = APIRouter(tags=["Coming Up"])


def going_on_for(ctx: AppContext, asker: Asker) -> GoingOn:
    return GoingOn(ctx.group_answers.seen_by(asker), ctx.options_search.seen_by(asker))


SeasonQuery = Annotated[int | None, Query(ge=0)]
EpisodeQuery = Annotated[int | None, Query(ge=0)]


def _scope(
    media_type: MediaType, season: SeasonQuery = None, episode: EpisodeQuery = None
) -> tuple[int | None, int | None]:
    is_of_movie = media_type is MediaType.MOVIE and season is not None
    if is_of_movie or (episode is not None and season is None):
        raise AppException(
            status_code=fastapi_status.HTTP_422_UNPROCESSABLE_CONTENT,
            code=ErrorCode.INVALID_INPUT,
            detail="An episode belongs to a season, and a season to a show.",
        )
    return season, episode


@router.post(
    "/titles/{media_type}/{tmdb_id}/add",
    response_model=QuickAddResult,
    summary="Add a title, or one season or episode. Answers before anything is searched.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def add_to_library(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    scope: tuple[int | None, int | None] = Depends(_scope),
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> QuickAddResult:
    return await add(ctx, asker, media_type, tmdb_id, *scope)


@router.delete(
    "/titles/{media_type}/{tmdb_id}/add",
    response_model=CancelResult,
    summary="Undo: take back what the asker added in the last minute.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def undo_add(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    scope: tuple[int | None, int | None] = Depends(_scope),
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> CancelResult:
    return await undo(ctx, asker, media_type, tmdb_id, *scope)


@router.get(
    "/coming-up",
    response_model=ComingUpResponse,
    summary="One card per title in the first group that applies; for an admin also what waits "
    "for one.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def coming_up(
    request: Request, asker: Asker = Depends(get_asker), ctx: AppContext = Depends(get_context)
) -> ComingUpResponse:
    page = await ctx.coming_up.current()
    items = items_for(ctx, asker, page.attention)
    return page_for(page, ctx.household, items, going_on_for(ctx, asker))


@router.delete(
    "/coming-up/{media_type}/{tmdb_id}",
    response_model=CancelResult,
    summary="Cancel: off the list, and unfinished downloads deleted. The library stays.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def cancel_title(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> CancelResult:
    return await cancel(ctx, asker, media_type, tmdb_id)


@router.get(
    "/titles/{media_type}/{tmdb_id}/status",
    response_model=ComingUpCard,
    summary="How one title stands: the card the Coming Up page has for it.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def title_status(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> ComingUpCard:
    page = await ctx.coming_up.current()
    items = items_for(ctx, asker, page.attention)
    card = status_for(page, ctx.household, items, media_type, tmdb_id, going_on_for(ctx, asker))
    if card is None:
        raise AppException(
            status_code=fastapi_status.HTTP_404_NOT_FOUND,
            code=ErrorCode.TITLE_NOT_FOUND,
            detail="Nothing is on its way for this title.",
        )
    return card

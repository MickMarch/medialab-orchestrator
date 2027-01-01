"""Coming Up router: when everything that was added can be watched."""

from fastapi import APIRouter, Depends, Request
from fastapi import status as fastapi_status
from medialab_contracts import CancelResult, ComingUpCard, ComingUpResponse, MediaType

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_COMING_UP, RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.adding import cancel
from medialab_orchestrator.services.attention_items import items_for
from medialab_orchestrator.services.coming_up import page_for, status_for
from medialab_orchestrator.services.household import Asker

router = APIRouter(tags=["Coming Up"])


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
    return page_for(page, ctx.household, items_for(ctx, asker, page.attention))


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
    card = status_for(page, ctx.household, items, media_type, tmdb_id)
    if card is None:
        raise AppException(
            status_code=fastapi_status.HTTP_404_NOT_FOUND,
            code=ErrorCode.TITLE_NOT_FOUND,
            detail="Nothing is on its way for this title.",
        )
    return card

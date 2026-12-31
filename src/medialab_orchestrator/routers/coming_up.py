"""Coming Up router: when everything that was added can be watched."""

from fastapi import APIRouter, Depends, Request
from medialab_contracts import CancelResult, ComingUpResponse, MediaType

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_COMING_UP, RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.adding import cancel
from medialab_orchestrator.services.attention_items import items_for
from medialab_orchestrator.services.coming_up import page_for
from medialab_orchestrator.services.household import Asker

router = APIRouter(prefix="/coming-up", tags=["Coming Up"])


@router.get(
    "",
    response_model=ComingUpResponse,
    summary="One card per title in the first group that applies; for an admin also what waits "
    "for one.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def coming_up(
    request: Request, asker: Asker = Depends(get_asker), ctx: AppContext = Depends(get_context)
) -> ComingUpResponse:
    page = await ctx.coming_up.current()
    return page_for(asker, page, ctx.household, items_for(ctx, asker, page.attention))


@router.delete(
    "/{media_type}/{tmdb_id}",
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

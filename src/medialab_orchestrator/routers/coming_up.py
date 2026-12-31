"""Coming Up router: when everything that was added can be watched."""

from fastapi import APIRouter, Depends, Request
from fastapi import status as fastapi_status
from medialab_contracts import CancelResult, ComingUpResponse, MediaType, OverLimitDecision

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_COMING_UP, RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.adding import cancel, decide_over_limit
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
    return page_for(asker, await ctx.coming_up.current(), ctx.household)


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


@router.post(
    "/{media_type}/{tmdb_id}/over-limit",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Add what is over a limit, or leave it at what is there.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def over_limit(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    body: OverLimitDecision,
    ctx: AppContext = Depends(get_context),
) -> None:
    await decide_over_limit(ctx, media_type, tmdb_id, body)

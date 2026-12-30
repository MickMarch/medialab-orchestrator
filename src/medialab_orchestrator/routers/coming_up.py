"""Coming Up router: when everything that was added can be watched."""

from fastapi import APIRouter, Depends, Request
from medialab_contracts import ComingUpResponse

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_COMING_UP, limiter

router = APIRouter(prefix="/coming-up", tags=["Coming Up"])


@router.get(
    "",
    response_model=ComingUpResponse,
    summary="What needs attention, and one card per title in the first group that applies.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def coming_up(request: Request, ctx: AppContext = Depends(get_context)) -> ComingUpResponse:
    return await ctx.coming_up.current()

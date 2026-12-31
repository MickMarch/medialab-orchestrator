"""Attention router: what needs somebody, and dealing with it."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request
from medialab_contracts import (
    LIBRARY_ITEM_ID_PATTERN,
    AttentionAction,
    AttentionResponse,
    AttentionResult,
)

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_COMING_UP, RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.attention_desk import act, attention_for, done_with
from medialab_orchestrator.services.household import Asker

router = APIRouter(tags=["Attention"])

_ITEM_ID_MAX_LENGTH = 100


@router.get(
    "/attention",
    response_model=AttentionResponse,
    summary="For an admin everything that needs one, for anyone else their own stuck downloads.",
)
@limiter.limit(RATE_LIMIT_COMING_UP)
async def attention(
    request: Request, asker: Asker = Depends(get_asker), ctx: AppContext = Depends(get_context)
) -> AttentionResponse:
    return AttentionResponse(items=await attention_for(ctx, asker))


@router.post(
    "/attention/{item_id}/{action}",
    response_model=AttentionResult,
    summary="Deal with one item. Refused when it was dealt with already.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def deal_with(
    request: Request,
    item_id: Annotated[str, Path(max_length=_ITEM_ID_MAX_LENGTH)],
    action: AttentionAction,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> AttentionResult:
    return await act(ctx, asker, item_id, action)


@router.post(
    "/library/{item_id}/done-with",
    response_model=AttentionResult,
    summary="Tell the admins that a title is not needed anymore.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def done_with_title(
    request: Request,
    item_id: Annotated[str, Path(pattern=LIBRARY_ITEM_ID_PATTERN)],
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> AttentionResult:
    return await done_with(ctx, asker, item_id)

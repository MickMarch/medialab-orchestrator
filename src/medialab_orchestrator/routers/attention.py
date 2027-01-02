"""Attention router: what needs somebody, and dealing with it."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status
from medialab_contracts import (
    LIBRARY_ITEM_ID_PATTERN,
    AcceptFoundRequest,
    AttentionAction,
    AttentionResponse,
    AttentionResult,
    GroupAnswerRequest,
    MediaType,
    OptionsSearchRequest,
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
    return AttentionResponse(
        items=await attention_for(ctx, asker),
        can_search=asker.is_admin,
        search=next(iter(ctx.options_search.seen_by(asker).values()), None),
    )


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
    "/titles/{media_type}/{tmdb_id}/attention/{action}",
    response_model=AttentionResult,
    status_code=status.HTTP_202_ACCEPTED,
    summary="One answer for several items of a title. Its progress is on the card of the title.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def deal_with_several(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    action: AttentionAction,
    body: GroupAnswerRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> AttentionResult:
    return await ctx.group_answers.start(asker, (media_type, tmdb_id), body.item_ids, action)


@router.post(
    "/titles/{media_type}/{tmdb_id}/search",
    response_model=AttentionResult,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Look for other copies with lower quality or fewer sharers. Nothing starts yet.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def search_with_options(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    body: OptionsSearchRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> AttentionResult:
    return await ctx.options_search.start(asker, (media_type, tmdb_id), body)


@router.delete(
    "/titles/{media_type}/{tmdb_id}/search",
    response_model=AttentionResult,
    summary="End that search, or forget what it found.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def forget_search(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    ctx: AppContext = Depends(get_context),
) -> AttentionResult:
    return await ctx.options_search.forget((media_type, tmdb_id))


@router.post(
    "/titles/{media_type}/{tmdb_id}/search/accept",
    response_model=AttentionResult,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Get what that search found. It can be used for an hour.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def accept_found(
    request: Request,
    media_type: MediaType,
    tmdb_id: int,
    body: AcceptFoundRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> AttentionResult:
    return await ctx.options_search.accept(asker, (media_type, tmdb_id), body.search_id)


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

"""Notices router: the bot collects and reports messages, the web page shows them."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request
from fastapi import status as fastapi_status
from medialab_contracts import NoticeResultsRequest, NoticesResponse, PendingNoticesResponse

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.notices import notice_warnings
from medialab_orchestrator.store.notices import (
    NoticeNotFailedError,
    NoticeNotFoundError,
    RecipientNotApprovedError,
)

_DISCORD_ID_PATTERN = r"^[0-9]{1,20}$"
DiscordUserId = Annotated[str, Path(pattern=_DISCORD_ID_PATTERN)]

router = APIRouter(prefix="/notices", tags=["Notices"])


@router.get(
    "/pending",
    response_model=PendingNoticesResponse,
    summary="Messages waiting to be sent, already worded; also marks the bot as seen.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def pending_notices(
    request: Request, ctx: AppContext = Depends(get_context)
) -> PendingNoticesResponse:
    return PendingNoticesResponse(notices=ctx.notices.hand_out(config.media_notice_detail))


@router.post(
    "/results",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="What Discord said about each message: sent, failed or try again.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def report_results(
    request: Request, body: NoticeResultsRequest, ctx: AppContext = Depends(get_context)
) -> None:
    ctx.notices.record(body.results)


@router.get(
    "",
    response_model=NoticesResponse,
    summary="Everything undelivered and the latest sent messages, newest first.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_notices(request: Request, ctx: AppContext = Depends(get_context)) -> NoticesResponse:
    detail = config.media_notice_detail
    return NoticesResponse(
        detail=detail,
        recipients=ctx.notices.recipient_count(),
        notices=ctx.notices.history(detail),
        warnings=notice_warnings(ctx.notices),
    )


@router.post(
    "/test",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Queue a test message for everyone who turned messages on.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def send_test(request: Request, ctx: AppContext = Depends(get_context)) -> None:
    if not ctx.notices.add_test():
        raise AppException(
            status_code=fastapi_status.HTTP_409_CONFLICT,
            code=ErrorCode.INVALID_INPUT,
            detail="Nobody has messages on yet. In Discord, write menu to the bot, then Messages.",
        )


@router.post(
    "/{notice_id}/retry",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Send a failed message again.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def retry_notice(
    request: Request, notice_id: int, ctx: AppContext = Depends(get_context)
) -> None:
    try:
        ctx.notices.retry(notice_id)
    except NoticeNotFoundError as exc:
        raise AppException(
            status_code=fastapi_status.HTTP_404_NOT_FOUND,
            code=ErrorCode.INVALID_INPUT,
            detail=f"No message {notice_id}.",
        ) from exc
    except NoticeNotFailedError as exc:
        raise AppException(
            status_code=fastapi_status.HTTP_409_CONFLICT,
            code=ErrorCode.INVALID_INPUT,
            detail=f"Message {notice_id} has not failed.",
        ) from exc


@router.put(
    "/recipients/{discord_user_id}",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Turn messages on for one person.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def add_recipient(
    request: Request, discord_user_id: DiscordUserId, ctx: AppContext = Depends(get_context)
) -> None:
    try:
        ctx.notices.add_recipient(discord_user_id)
    except RecipientNotApprovedError as exc:
        raise AppException(
            status_code=fastapi_status.HTTP_403_FORBIDDEN,
            code=ErrorCode.INVALID_INPUT,
            detail="Only a person who may use the bot gets messages.",
        ) from exc


@router.delete(
    "/recipients/{discord_user_id}",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Turn messages off for one person and discard what has not reached them.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def remove_recipient(
    request: Request, discord_user_id: DiscordUserId, ctx: AppContext = Depends(get_context)
) -> None:
    ctx.notices.remove_recipient(discord_user_id)

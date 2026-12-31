"""Notifications router: the notification centre of the web UI."""

from fastapi import APIRouter, Depends, Request
from fastapi import status as fastapi_status
from medialab_contracts import (
    NotificationCountResponse,
    NotificationsResponse,
    NotificationsSeenRequest,
)

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.notifications import notifications_with_posters

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get(
    "",
    response_model=NotificationsResponse,
    summary="News about followed titles and finished downloads of 90 days, newest first.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_notifications(
    request: Request, asker: Asker = Depends(get_asker), ctx: AppContext = Depends(get_context)
) -> NotificationsResponse:
    return NotificationsResponse(
        notifications=await notifications_with_posters(ctx.notifications, ctx.torrent, asker.id)
    )


@router.get(
    "/count", response_model=NotificationCountResponse, summary="How many are new to this person."
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def count_notifications(
    request: Request, asker: Asker = Depends(get_asker), ctx: AppContext = Depends(get_context)
) -> NotificationCountResponse:
    return NotificationCountResponse(new=ctx.notifications.new_count(asker.id))


@router.post(
    "/seen",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Everything up to this one was seen.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def notifications_seen(
    request: Request,
    body: NotificationsSeenRequest,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> None:
    ctx.notifications.mark_seen(body.up_to, asker.id)

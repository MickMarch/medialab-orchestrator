"""Leftovers: list what belongs to nothing anymore, and remove what was picked."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi import status as fastapi_status
from medialab_contracts import LeftoversRemoveRequest, LeftoversRemoveResult, LeftoversResponse

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.schemas.errors import ErrorResponse
from medialab_orchestrator.services.leftovers import LeftoversService

router = APIRouter(prefix="/library/leftovers", tags=["Library"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse, "description": "Missing or invalid API key."},
    409: {"model": ErrorResponse, "description": "Refused, with the reason."},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded."},
    502: {"model": ErrorResponse, "description": "Downstream worker unavailable."},
}


def _service(ctx: AppContext = Depends(get_context)) -> LeftoversService:
    return LeftoversService(
        jobs=ctx.store, torrent_client=ctx.torrent, jellyfin_client=ctx.jellyfin, tidy=ctx.tidy
    )


@router.get(
    "",
    response_model=LeftoversResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Files and torrents that belong to nothing anymore. No side effects.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_leftovers(
    request: Request, service: LeftoversService = Depends(_service)
) -> LeftoversResponse:
    return await service.look()


@router.post(
    "/remove",
    response_model=LeftoversRemoveResult,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Delete the picked leftovers, for good.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def remove_leftovers(
    request: Request,
    payload: LeftoversRemoveRequest,
    service: LeftoversService = Depends(_service),
) -> LeftoversRemoveResult:
    return await service.remove(payload)

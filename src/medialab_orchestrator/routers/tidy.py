"""Tidy names: preview, run, continue and undo renaming the library."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi import status as fastapi_status
from medialab_contracts import TidyPreview, TidyRun, TidyRunRequest, TidyRunResponse

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.schemas.errors import ErrorResponse

router = APIRouter(prefix="/library/tidy", tags=["Library"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse, "description": "Missing or invalid API key."},
    409: {"model": ErrorResponse, "description": "Refused, with the reason."},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded."},
    502: {"model": ErrorResponse, "description": "Downstream worker unavailable."},
}


@router.get(
    "",
    response_model=TidyPreview,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Every title whose names differ from the documented ones. No side effects.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def preview(request: Request, ctx: AppContext = Depends(get_context)) -> TidyPreview:
    return await ctx.tidy.preview()


@router.post(
    "",
    response_model=TidyRun,
    status_code=fastapi_status.HTTP_202_ACCEPTED,
    summary="Rename the chosen titles in the background.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def start(
    request: Request, payload: TidyRunRequest, ctx: AppContext = Depends(get_context)
) -> TidyRun:
    return await ctx.tidy.start(payload)


@router.get(
    "/run",
    response_model=TidyRunResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="The last run and how far it is.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def last_run(request: Request, ctx: AppContext = Depends(get_context)) -> TidyRunResponse:
    return TidyRunResponse(run=ctx.tidy.last_run())


@router.post(
    "/run/continue",
    response_model=TidyRun,
    status_code=fastapi_status.HTTP_202_ACCEPTED,
    summary="Go on with a run that stopped early.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def resume(request: Request, ctx: AppContext = Depends(get_context)) -> TidyRun:
    return await ctx.tidy.resume()


@router.post(
    "/run/undo",
    response_model=TidyRun,
    status_code=fastapi_status.HTTP_202_ACCEPTED,
    summary="Give every title of the last run its old names back.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def undo(request: Request, ctx: AppContext = Depends(get_context)) -> TidyRun:
    return await ctx.tidy.undo()

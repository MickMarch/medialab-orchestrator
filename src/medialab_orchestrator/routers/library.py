"""Library router: every title Jellyfin holds, its poster, and deleting one."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi import status as fastapi_status
from medialab_contracts import (
    LIBRARY_ITEM_ID_PATTERN,
    LibraryDeleteRequest,
    LibraryDeleteResult,
    LibraryDeletionPlan,
    LibraryFilesResponse,
    LibraryPlansRequest,
    LibraryPlansResponse,
    LibrarySelection,
    LibraryTitlesResponse,
)

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, RATE_LIMIT_POSTER, limiter
from medialab_orchestrator.schemas.errors import ErrorResponse
from medialab_orchestrator.services.library import LibraryService

router = APIRouter(prefix="/library", tags=["Library"])

ItemId = Annotated[str, Path(pattern=LIBRARY_ITEM_ID_PATTERN)]

_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse, "description": "Missing or invalid API key."},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded."},
    502: {"model": ErrorResponse, "description": "Downstream worker unavailable."},
}
_TITLE_ERRORS = {
    **_ERRORS,
    404: {"model": ErrorResponse, "description": "Jellyfin has no such title."},
}


def _service(ctx: AppContext = Depends(get_context)) -> LibraryService:
    return LibraryService(
        store=ctx.store,
        watchlist=ctx.watchlist,
        torrent_client=ctx.torrent,
        jellyfin_client=ctx.jellyfin,
    )


@router.get(
    "",
    response_model=LibraryTitlesResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Every movie and show in Jellyfin.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_library(
    request: Request, details: bool = False, ctx: AppContext = Depends(get_context)
) -> LibraryTitlesResponse:
    return await ctx.library_list.titles(details=details)


@router.get(
    "/{item_id}/files",
    response_model=LibraryFilesResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="The video files behind a title, with season and episode for a show.",
    responses=_TITLE_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def title_files(
    request: Request, item_id: ItemId, service: LibraryService = Depends(_service)
) -> LibraryFilesResponse:
    return await service.files(item_id)


@router.get(
    "/{item_id}/poster",
    response_class=Response,
    status_code=fastapi_status.HTTP_200_OK,
    summary="A title's poster image.",
    responses=_TITLE_ERRORS,
)
@limiter.limit(RATE_LIMIT_POSTER)
async def poster(
    request: Request, item_id: ItemId, ctx: AppContext = Depends(get_context)
) -> Response:
    content, media_type = await ctx.jellyfin.library_poster(item_id)
    return Response(content=content, media_type=media_type)


@router.post(
    "/deletion-plan",
    response_model=LibraryDeletionPlan,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Every file deleting a title, season or episode would remove. No side effects.",
    responses=_TITLE_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def deletion_plan(
    request: Request, payload: LibrarySelection, service: LibraryService = Depends(_service)
) -> LibraryDeletionPlan:
    return await service.plan(payload)


@router.post(
    "/deletion-plans",
    response_model=LibraryPlansResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="The deletion plan of several whole titles. No side effects.",
    responses=_ERRORS,
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def deletion_plans(
    request: Request, payload: LibraryPlansRequest, service: LibraryService = Depends(_service)
) -> LibraryPlansResponse:
    return LibraryPlansResponse(plans=await service.plans(payload.item_ids))


@router.post(
    "/delete",
    response_model=LibraryDeleteResult,
    status_code=fastapi_status.HTTP_200_OK,
    summary="Delete what the confirmed plan listed, for good.",
    responses={
        **_TITLE_ERRORS,
        409: {"model": ErrorResponse, "description": "Refused, or the files changed since."},
    },
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def delete(
    request: Request, payload: LibraryDeleteRequest, service: LibraryService = Depends(_service)
) -> LibraryDeleteResult:
    return await service.delete(payload)

"""Title pages, person pages and people search, proxied from torrent-downloader
and annotated with watchlist and library state. Creates no job."""

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi import status as fastapi_status
from medialab_contracts import (
    DEFAULT_CREDITS_PAGE_SIZE,
    PEOPLE_PAGE_SIZES,
    SUGGEST_QUERY_MAX_LENGTH,
    SUGGEST_QUERY_MIN_LENGTH,
    CreditKind,
    CreditSort,
    MediaType,
    PeopleSearchResponse,
    PersonCreditsPage,
    SuggestionsResponse,
    SuggestKind,
    TitleDetail,
)

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_SEARCH, RATE_LIMIT_SUGGEST, limiter
from medialab_orchestrator.schemas.errors import ErrorResponse
from medialab_orchestrator.services.discover import library_tmdb_ids
from medialab_orchestrator.services.people import annotate_title, credits_page

router = APIRouter(tags=["People"])

_FIRST_PAGE = 1
_QUERY_MIN_LENGTH = 1

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse, "description": "Missing or invalid API key."},
    404: {"model": ErrorResponse, "description": "TMDB has no such title or person."},
    422: {"model": ErrorResponse, "description": "Invalid path or query parameter."},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded."},
    502: {"model": ErrorResponse, "description": "Downstream worker unavailable."},
    503: {"model": ErrorResponse, "description": "TMDB unavailable (TMDB_UNAVAILABLE)."},
}


@router.get(
    "/search/suggest",
    response_model=SuggestionsResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="The best few names for a half-typed title or person.",
    responses=_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_SUGGEST)
async def suggest(
    request: Request,
    query: str = Query(min_length=SUGGEST_QUERY_MIN_LENGTH, max_length=SUGGEST_QUERY_MAX_LENGTH),
    kind: SuggestKind = SuggestKind.TITLES,
    ctx: AppContext = Depends(get_context),
) -> SuggestionsResponse:
    return await ctx.torrent.suggest(query, kind)


@router.get(
    "/titles/{media_type}/{tmdb_id}",
    response_model=TitleDetail,
    status_code=fastapi_status.HTTP_200_OK,
    summary="A title with cast and crew, watchlist and library flags.",
    responses=_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_SEARCH)
async def title_page(
    request: Request, media_type: MediaType, tmdb_id: int, ctx: AppContext = Depends(get_context)
) -> TitleDetail:
    title = await ctx.torrent.title_detail(media_type, tmdb_id)
    return annotate_title(
        title,
        watchlist=ctx.watchlist.marks(media_type),
        in_library=await library_tmdb_ids(ctx.jellyfin, media_type),
    )


@router.get(
    "/people/{person_id}",
    response_model=PersonCreditsPage,
    status_code=fastapi_status.HTTP_200_OK,
    summary="A person and one page of their credits, filtered and sorted.",
    responses=_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_SEARCH)
async def person_page(
    request: Request,
    person_id: int,
    page: int = Query(default=_FIRST_PAGE, ge=_FIRST_PAGE),
    page_size: int = Query(default=DEFAULT_CREDITS_PAGE_SIZE),
    sort: CreditSort = CreditSort.POPULAR,
    kind: CreditKind = CreditKind.ALL,
    ctx: AppContext = Depends(get_context),
) -> PersonCreditsPage:
    if page_size not in PEOPLE_PAGE_SIZES:
        raise AppException(
            status_code=fastapi_status.HTTP_422_UNPROCESSABLE_CONTENT,
            code=ErrorCode.INVALID_INPUT,
            detail=f"page_size must be one of {', '.join(map(str, PEOPLE_PAGE_SIZES))}.",
        )
    person = await ctx.torrent.person_detail(person_id)
    return await credits_page(
        person,
        jellyfin=ctx.jellyfin,
        watchlist=ctx.watchlist,
        page=page,
        page_size=page_size,
        sort=sort,
        kind=kind,
    )


@router.get(
    "/search/people",
    response_model=PeopleSearchResponse,
    status_code=fastapi_status.HTTP_200_OK,
    summary="People by name, one TMDB page (proxied to torrent-downloader).",
    responses=_ERROR_RESPONSES,
)
@limiter.limit(RATE_LIMIT_SEARCH)
async def search_people(
    request: Request,
    query: str = Query(min_length=_QUERY_MIN_LENGTH),
    page: int = Query(default=_FIRST_PAGE, ge=_FIRST_PAGE),
    ctx: AppContext = Depends(get_context),
) -> PeopleSearchResponse:
    return await ctx.torrent.search_people(query, page)

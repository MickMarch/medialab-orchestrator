"""Household router: signing in, who may use medialab, and their pictures."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi import status as fastapi_status
from medialab_contracts import (
    ACCOUNT_ID_PATTERN,
    PICTURE_MAX_BYTES,
    ApproveRequest,
    Caller,
    HouseholdPerson,
    HouseholdResponse,
    PersonUpdate,
    SignInRequest,
    SignInResult,
)

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, RATE_LIMIT_POSTER, limiter
from medialab_orchestrator.services.household import Asker

router = APIRouter(prefix="/household", tags=["Household"])

PersonId = Annotated[str, Path(pattern=ACCOUNT_ID_PATTERN)]


@router.post(
    "/sign-in",
    response_model=SignInResult,
    summary="Check a Jellyfin name and password. Answers the session, or who can let them in.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def sign_in(
    request: Request, body: SignInRequest, ctx: AppContext = Depends(get_context)
) -> SignInResult:
    return await ctx.household.sign_in(body)


@router.get("/me", response_model=Caller, summary="Who the call is for.")
@limiter.limit(RATE_LIMIT_POSTER)
async def who_am_i(request: Request, asker: Asker = Depends(get_asker)) -> Caller:
    return Caller(person=asker.person, name=asker.name, role=asker.role)


@router.get("", response_model=HouseholdResponse, summary="Everyone who signed in.")
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_people(
    request: Request, ctx: AppContext = Depends(get_context)
) -> HouseholdResponse:
    return HouseholdResponse(people=ctx.household.people.people())


@router.post(
    "/{person_id}/approve",
    response_model=HouseholdPerson,
    summary="Let this person in. Whoever is in already keeps their role.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def approve(
    request: Request,
    person_id: PersonId,
    body: ApproveRequest,
    ctx: AppContext = Depends(get_context),
) -> HouseholdPerson:
    return ctx.household.approve(person_id, body.role)


@router.put(
    "/{person_id}",
    response_model=HouseholdPerson,
    summary="Change the name; for an admin also the role and the Discord person.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def update(
    request: Request,
    person_id: PersonId,
    body: PersonUpdate,
    asker: Asker = Depends(get_asker),
    ctx: AppContext = Depends(get_context),
) -> HouseholdPerson:
    return ctx.household.update(asker, person_id, body)


@router.delete(
    "/{person_id}",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Refuse or remove this person: signed out everywhere. What they added stays.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def remove(
    request: Request, person_id: PersonId, ctx: AppContext = Depends(get_context)
) -> None:
    ctx.household.remove(person_id)


@router.post(
    "/{person_id}/sign-out",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Sign this person out of the web UI on every device.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def sign_out(
    request: Request, person_id: PersonId, ctx: AppContext = Depends(get_context)
) -> None:
    ctx.household.sign_out(person_id)


@router.get("/{person_id}/picture", response_class=Response, summary="Their picture.")
@limiter.limit(RATE_LIMIT_POSTER)
async def picture(
    request: Request, person_id: PersonId, ctx: AppContext = Depends(get_context)
) -> Response:
    ctx.household.require(person_id)
    content, media_type = await ctx.jellyfin.account_picture(person_id)
    return Response(content=content, media_type=media_type)


@router.put(
    "/{person_id}/picture",
    response_model=HouseholdPerson,
    summary="Save a JPEG, PNG or WebP as their picture, in Jellyfin.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def save_picture(
    request: Request, person_id: PersonId, ctx: AppContext = Depends(get_context)
) -> HouseholdPerson:
    ctx.household.require(person_id)
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > PICTURE_MAX_BYTES:
            raise AppException(
                status_code=fastapi_status.HTTP_413_CONTENT_TOO_LARGE,
                code=ErrorCode.INVALID_INPUT,
                detail="The picture is larger than 10 MB.",
            )
    return ctx.household.picture_saved(
        await ctx.jellyfin.save_account_picture(person_id, bytes(raw))
    )


@router.delete(
    "/{person_id}/picture", response_model=HouseholdPerson, summary="Remove their picture."
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def remove_picture(
    request: Request, person_id: PersonId, ctx: AppContext = Depends(get_context)
) -> HouseholdPerson:
    ctx.household.require(person_id)
    await ctx.jellyfin.remove_account_picture(person_id)
    return ctx.household.picture_removed(person_id)

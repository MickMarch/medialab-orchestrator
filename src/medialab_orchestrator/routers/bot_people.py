"""Bot people router: the bot reports who wrote to it, the web page approves them."""

from fastapi import APIRouter, Depends, Request
from fastapi import status as fastapi_status
from medialab_contracts import BotPeopleResponse, BotPerson, BotPersonSeenRequest

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import RATE_LIMIT_DEFAULT, limiter
from medialab_orchestrator.routers.notices import DiscordUserId
from medialab_orchestrator.store.bot_people import BotPersonNotFoundError

router = APIRouter(prefix="/bot/people", tags=["Bot people"])


def _not_found(discord_user_id: str) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_404_NOT_FOUND,
        code=ErrorCode.INVALID_INPUT,
        detail=f"Nobody with the Discord id {discord_user_id} is on the list.",
    )


@router.get(
    "",
    response_model=BotPeopleResponse,
    summary="Everyone approved, then the latest people who wrote to the bot and are not.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def list_people(
    request: Request, ctx: AppContext = Depends(get_context)
) -> BotPeopleResponse:
    return BotPeopleResponse(people=ctx.bot_people.list_people())


@router.put(
    "/{discord_user_id}",
    response_model=BotPerson,
    summary="Note that this person wrote to the bot, and say whether they are approved.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def person_seen(
    request: Request,
    discord_user_id: DiscordUserId,
    body: BotPersonSeenRequest,
    ctx: AppContext = Depends(get_context),
) -> BotPerson:
    return ctx.bot_people.seen(discord_user_id, body.username, body.display_name)


@router.post(
    "/{discord_user_id}/approve",
    response_model=BotPerson,
    summary="Let this person use the bot; it says hello to them.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def approve_person(
    request: Request, discord_user_id: DiscordUserId, ctx: AppContext = Depends(get_context)
) -> BotPerson:
    try:
        return ctx.bot_people.approve(discord_user_id)
    except BotPersonNotFoundError as exc:
        raise _not_found(discord_user_id) from exc


@router.delete(
    "/{discord_user_id}",
    status_code=fastapi_status.HTTP_204_NO_CONTENT,
    summary="Remove or forget this person; their messages stop too.",
)
@limiter.limit(RATE_LIMIT_DEFAULT)
async def remove_person(
    request: Request, discord_user_id: DiscordUserId, ctx: AppContext = Depends(get_context)
) -> None:
    try:
        ctx.bot_people.remove(discord_user_id)
        ctx.household.people.disconnect_discord(discord_user_id)
    except BotPersonNotFoundError as exc:
        raise _not_found(discord_user_id) from exc

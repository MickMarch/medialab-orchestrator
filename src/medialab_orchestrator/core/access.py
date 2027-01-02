"""Who may use each address of the gateway.

Every address is listed here, and one that is not is refused. The web UI and the bot
hide what a person cannot do, but this decides.
"""

from enum import Enum
from typing import Annotated

from fastapi import Depends, Request
from medialab_contracts import API_PREFIX, PERSON_HEADER, MediaType

from medialab_orchestrator.core.deps import AppContext, get_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.household import Asker, admin_only, signed_out


class Access(Enum):
    SERVICE = "service"
    """The bot, the web UI or setup for itself, and an admin."""
    GENERAL = "general"
    """Everyone who was let in."""
    OWNER = "owner"
    """Whoever added the title, and an admin."""
    SELF = "self"
    """The person the address names, and an admin."""
    ADMIN = "admin"
    ADMIN_ON_WEB = "admin on web"
    """Who may use medialab is never decided from Discord, where an account that is
    not the person's anymore would let others in."""


ACCESS: dict[tuple[str, str], Access] = {
    # Finding something
    ("GET", "/search/tmdb"): Access.GENERAL,
    ("GET", "/search/tmdb/{media_type}/{tmdb_id}"): Access.GENERAL,
    ("GET", "/search/tmdb/{media_type}/{tmdb_id}/videos"): Access.GENERAL,
    ("GET", "/search/suggest"): Access.GENERAL,
    ("GET", "/search/people"): Access.GENERAL,
    ("GET", "/titles/{media_type}/{tmdb_id}"): Access.GENERAL,
    ("GET", "/titles/{media_type}/{tmdb_id}/status"): Access.GENERAL,
    ("GET", "/people/{person_id}"): Access.GENERAL,
    ("GET", "/discover/{media_type}"): Access.GENERAL,
    ("GET", "/discover/{media_type}/genres"): Access.GENERAL,
    ("GET", "/shows/{tmdb_id}"): Access.GENERAL,
    ("GET", "/shows/{tmdb_id}/episode-groups"): Access.GENERAL,
    # Choosing a version
    ("GET", "/search/torrents"): Access.ADMIN,
    ("GET", "/search/torrents/progress"): Access.ADMIN,
    ("DELETE", "/search/cache"): Access.ADMIN,
    ("POST", "/download"): Access.ADMIN,
    # Adding
    ("POST", "/download/best"): Access.GENERAL,
    ("POST", "/titles/{media_type}/{tmdb_id}/add"): Access.GENERAL,
    # Only what they just added themselves.
    ("DELETE", "/titles/{media_type}/{tmdb_id}/add"): Access.GENERAL,
    ("PUT", "/watchlist/{media_type}/{tmdb_id}"): Access.GENERAL,
    ("PUT", "/watchlist/movie/{tmdb_id}/follow"): Access.GENERAL,
    ("PUT", "/watchlist/{media_type}/{tmdb_id}/follow"): Access.GENERAL,
    # What was added
    ("GET", "/coming-up"): Access.GENERAL,
    # Only their own downloads when the title is not theirs.
    ("DELETE", "/coming-up/{media_type}/{tmdb_id}"): Access.GENERAL,
    # Each sees their own items, and an action is refused for any other.
    ("GET", "/attention"): Access.GENERAL,
    ("POST", "/attention/{item_id}/{action}"): Access.GENERAL,
    ("POST", "/titles/{media_type}/{tmdb_id}/attention/{action}"): Access.GENERAL,
    ("POST", "/titles/{media_type}/{tmdb_id}/search"): Access.ADMIN,
    ("DELETE", "/titles/{media_type}/{tmdb_id}/search"): Access.ADMIN,
    ("POST", "/titles/{media_type}/{tmdb_id}/search/accept"): Access.ADMIN,
    ("GET", "/watchlist"): Access.GENERAL,
    ("GET", "/watchlist/upcoming"): Access.GENERAL,
    ("GET", "/watchlist/movie/{tmdb_id}/release"): Access.GENERAL,
    ("GET", "/watchlist/{media_type}/{tmdb_id}/episodes"): Access.GENERAL,
    ("DELETE", "/watchlist/{media_type}/{tmdb_id}"): Access.OWNER,
    ("DELETE", "/watchlist/{media_type}/{tmdb_id}/follow"): Access.OWNER,
    ("POST", "/watchlist/movie/{tmdb_id}/retry"): Access.OWNER,
    ("POST", "/watchlist/{media_type}/{tmdb_id}/follow/check"): Access.OWNER,
    (
        "DELETE",
        "/watchlist/{media_type}/{tmdb_id}/episodes/{season}/{episode}/submission",
    ): Access.OWNER,
    ("POST", "/watchlist/movie/resume-all"): Access.ADMIN,
    ("POST", "/watchlist/{media_type}/{tmdb_id}/follow/pause"): Access.ADMIN,
    ("POST", "/watchlist/{media_type}/{tmdb_id}/follow/resume"): Access.ADMIN,
    # Downloads. A general user sees those of one title, which the address checks.
    ("GET", "/jobs"): Access.GENERAL,
    ("GET", "/jobs/{job_id}"): Access.ADMIN,
    ("GET", "/jobs/{job_id}/deletion-plan"): Access.ADMIN,
    ("DELETE", "/jobs/{job_id}"): Access.ADMIN,
    ("POST", "/jobs/{job_id}/dismiss"): Access.ADMIN,
    ("POST", "/jobs/{job_id}/redo"): Access.ADMIN,
    ("POST", "/jobs/{job_id}/retry"): Access.ADMIN,
    ("POST", "/jobs/deletion-plan"): Access.ADMIN,
    ("POST", "/jobs/delete"): Access.ADMIN,
    ("POST", "/jobs/dismiss"): Access.ADMIN,
    ("GET", "/transfers"): Access.ADMIN,
    ("POST", "/transfers/stop-seeding"): Access.ADMIN,
    ("GET", "/storage"): Access.ADMIN,
    ("POST", "/webhooks/torrent-complete"): Access.SERVICE,
    # The library
    ("GET", "/library"): Access.GENERAL,
    ("GET", "/library/{item_id}/files"): Access.GENERAL,
    ("GET", "/library/{item_id}/poster"): Access.GENERAL,
    ("POST", "/library/{item_id}/done-with"): Access.GENERAL,
    ("POST", "/library/deletion-plan"): Access.ADMIN,
    ("POST", "/library/deletion-plans"): Access.ADMIN,
    ("POST", "/library/delete"): Access.ADMIN,
    ("GET", "/library/leftovers"): Access.ADMIN,
    ("POST", "/library/leftovers/remove"): Access.ADMIN,
    ("GET", "/library/tidy"): Access.ADMIN,
    ("POST", "/library/tidy"): Access.ADMIN,
    ("GET", "/library/tidy/run"): Access.ADMIN,
    ("POST", "/library/tidy/run/continue"): Access.ADMIN,
    ("POST", "/library/tidy/run/undo"): Access.ADMIN,
    # People
    ("POST", "/household/sign-in"): Access.SERVICE,
    ("GET", "/household/me"): Access.GENERAL,
    ("GET", "/household"): Access.ADMIN,
    ("POST", "/household/{person_id}/approve"): Access.ADMIN_ON_WEB,
    ("POST", "/household/{person_id}/sign-out"): Access.SELF,
    ("PUT", "/household/{person_id}"): Access.SELF,
    ("DELETE", "/household/{person_id}"): Access.ADMIN_ON_WEB,
    ("GET", "/household/{person_id}/picture"): Access.GENERAL,
    ("PUT", "/household/{person_id}/picture"): Access.SELF,
    ("DELETE", "/household/{person_id}/picture"): Access.SELF,
    ("GET", "/bot/people"): Access.SERVICE,
    ("PUT", "/bot/people/{discord_user_id}"): Access.SERVICE,
    ("POST", "/bot/people/{discord_user_id}/approve"): Access.ADMIN_ON_WEB,
    ("DELETE", "/bot/people/{discord_user_id}"): Access.ADMIN_ON_WEB,
    # Messages
    ("GET", "/notifications"): Access.GENERAL,
    ("GET", "/notifications/count"): Access.GENERAL,
    ("POST", "/notifications/seen"): Access.GENERAL,
    ("GET", "/notices/pending"): Access.SERVICE,
    ("POST", "/notices/results"): Access.SERVICE,
    ("GET", "/notices"): Access.ADMIN,
    ("POST", "/notices/test"): Access.ADMIN,
    ("POST", "/notices/{notice_id}/retry"): Access.ADMIN,
    ("PUT", "/notices/recipients/{discord_user_id}"): Access.SELF,
    ("DELETE", "/notices/recipients/{discord_user_id}"): Access.SELF,
    # Settings. The bot reads the address of the web UI for whoever asks.
    ("GET", "/settings"): Access.SERVICE,
    ("PUT", "/settings/{service}/{key}"): Access.ADMIN,
    ("DELETE", "/settings/{service}/{key}"): Access.ADMIN,
    ("POST", "/credentials/{name}"): Access.SERVICE,
}

_MOVIE_ADDRESSES = "/watchlist/movie/"


def access_of(method: str, path: str) -> Access | None:
    return ACCESS.get((method, path.removeprefix(API_PREFIX)))


async def get_asker(request: Request, ctx: Annotated[AppContext, Depends(get_context)]) -> Asker:
    """Who the call is for. Refuses it when they may not use this address."""
    path = request.scope["route"].path
    access = access_of(request.method, path)
    if access is None:
        app_logger.error("Refused: nobody may use %s %s yet", request.method, path)
        raise admin_only()
    asker = ctx.household.asker(request.headers.get(PERSON_HEADER))
    if access is Access.ADMIN_ON_WEB and asker.is_from_discord:
        raise admin_only()
    if asker.is_admin:
        return asker
    if access is Access.SERVICE:
        if not asker.is_service:
            raise admin_only()
        return asker
    if asker.is_service:
        raise signed_out()
    if access in (Access.ADMIN, Access.ADMIN_ON_WEB):
        raise admin_only()
    if access is Access.SELF and not _is_self(asker, request.path_params):
        raise admin_only()
    if access is Access.OWNER:
        media_type, tmdb_id = _title(path, request.path_params)
        if not ctx.household.may_change(asker, media_type, tmdb_id):
            raise ctx.household.not_yours(media_type, tmdb_id)
    return asker


def _is_self(asker: Asker, params: dict[str, str]) -> bool:
    if "person_id" in params:
        return asker.person is not None and params["person_id"] == asker.person.id
    return (
        asker.discord_user_id is not None and params.get("discord_user_id") == asker.discord_user_id
    )


def _title(path: str, params: dict[str, str]) -> tuple[MediaType, int]:
    """Read before the address itself has checked them."""
    is_movie = _MOVIE_ADDRESSES in path
    try:
        media_type = MediaType.MOVIE if is_movie else MediaType(params["media_type"])
        return media_type, int(params["tmdb_id"])
    except (KeyError, ValueError) as exc:
        raise AppException(
            status_code=422, code=ErrorCode.INVALID_INPUT, detail="No such title."
        ) from exc

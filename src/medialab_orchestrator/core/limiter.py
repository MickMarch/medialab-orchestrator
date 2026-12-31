"""Rate limiter instance shared across the application."""

from fastapi import Request
from medialab_contracts import PERSON_HEADER
from slowapi import Limiter
from slowapi.util import get_remote_address

RATE_LIMIT_DEFAULT = "60/minute"
RATE_LIMIT_SEARCH = "20/minute"
# Asked while someone types, a few times for one name.
RATE_LIMIT_SUGGEST = "240/minute"
# Every open Coming Up page asks every few seconds, all from the web UI's address.
RATE_LIMIT_COMING_UP = "300/minute"
# The library page asks for one poster per title.
RATE_LIMIT_POSTER = "1200/minute"


def _who(request: Request) -> str:
    """Everyone comes from the address of the web UI or the bot."""
    return request.headers.get(PERSON_HEADER) or get_remote_address(request)


limiter = Limiter(key_func=_who)

"""Canonical title/year resolution from TMDB (via torrent-downloader).

Shared by the download-submit path (so a job shows its title immediately) and
the worker's RESOLVE_META step. torrent-downloader's TMDB-detail endpoints wrap
the raw TMDB body under ``data``; this unwraps it and pulls the canonical title +
year, with movies and shows using TMDB's own field names.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

import PTN
from fastapi import status as fastapi_status
from medialab_contracts import MediaType

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException, ErrorCode

_YEAR_LENGTH = 4

_seen: ContextVar[dict[tuple[MediaType, int], tuple[str, int]] | None] = ContextVar(
    "seen_titles", default=None
)


def remember_titles() -> None:
    """From here on this task asks once per title: it does the same for many episodes."""
    _seen.set({})


ORPHAN_TMDB_ID = 0
"""The tmdb_id of a job the completion webhook inserted for an unknown hash:
there is no TMDB identity to resolve, so the release name is parsed instead."""


def parse_release_title_year(release_name: str) -> tuple[str, int]:
    """``(title, year)`` parsed from a release name with PTN; the year is 0
    when the name carries none. Used only for orphan jobs, so a download that
    predates the gateway still lands under a readable folder."""
    parsed: dict[str, Any] = PTN.parse(release_name)
    title = str(parsed.get("title") or release_name).strip()
    year = parsed.get("year")
    return title, int(year) if isinstance(year, int) else 0


def extract_title_year(media_type: MediaType, detail_body: Any) -> tuple[str, int]:
    """Pull ``(title, year)`` from a torrent-downloader TMDB-detail response.

    ``detail_body`` is the full response (``{status, message, data}``); the raw
    TMDB dict is under ``data``. Returns ``("", 0)`` if the body is missing or
    has no usable fields, so a failed lookup degrades rather than raising.
    """
    data = detail_body.get("data") if isinstance(detail_body, dict) else None
    if not isinstance(data, dict):
        return "", 0
    if media_type is MediaType.MOVIE:
        title = data.get("title") or data.get("name") or ""
        date = data.get("release_date") or data.get("first_air_date") or ""
    else:
        title = data.get("name") or data.get("title") or ""
        date = data.get("first_air_date") or data.get("release_date") or ""
    year = int(date[:_YEAR_LENGTH]) if date[:_YEAR_LENGTH].isdigit() else 0
    return title, year


async def known_title(
    client: TorrentDownloaderClient, media_type: MediaType, tmdb_id: int
) -> tuple[str, int | None]:
    """What TMDB calls it, for a name that is not taken from whoever asks: another
    one would fetch something else under this id. Raises when it is not known."""
    title, year = await resolve_title_year(client, media_type, tmdb_id)
    if not title:
        raise AppException(
            status_code=fastapi_status.HTTP_404_NOT_FOUND,
            code=ErrorCode.INVALID_INPUT,
            detail="TMDB does not know this title.",
        )
    return title, year or None


async def resolve_title_year(
    client: TorrentDownloaderClient, media_type: MediaType, tmdb_id: int
) -> tuple[str, int]:
    """Fetch TMDB detail and extract ``(title, year)``."""
    seen = _seen.get()
    if seen is not None and (media_type, tmdb_id) in seen:
        return seen[media_type, tmdb_id]
    detail = await client.tmdb_detail(media_type, tmdb_id)
    found = extract_title_year(media_type, detail)
    if seen is not None:
        seen[media_type, tmdb_id] = found
    return found

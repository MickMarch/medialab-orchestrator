"""Client for the torrent-downloader worker service."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
from typing import Any

from medialab_contracts import (
    API_PREFIX,
    DiscoverList,
    DiscoverResponse,
    EpisodeGroupsResponse,
    GenresResponse,
    MediaType,
    MissReason,
    MovieAvailability,
    NoCandidateResponse,
    PeopleSearchResponse,
    PersonDetail,
    ReleaseQuality,
    SeriesEpisodesResponse,
    ShowNumbering,
    ShowOrigin,
    SuggestionsResponse,
    SuggestKind,
    TitleDetail,
    TorrentSearchScope,
    VideosResponse,
)
from pydantic import ValidationError

from medialab_orchestrator.clients.base import DownstreamClient
from medialab_orchestrator.clients.pace import SearchPace
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import ErrorCode

# TMDB outages and out-of-range pages keep their meaning for the UI instead of
# collapsing into DOWNSTREAM_UNAVAILABLE.
_DISCOVER_RELAYED = frozenset({ErrorCode.TMDB_UNAVAILABLE, ErrorCode.INVALID_INPUT})
# A title or person TMDB does not have is a 404 the page can show.
_LOOKUP_RELAYED = _DISCOVER_RELAYED | {ErrorCode.TMDB_NOT_FOUND}
# A details page the downloader could not fetch is retryable; the UI says so
# instead of showing a generic gateway failure.
_DOWNLOAD_RELAYED = frozenset({ErrorCode.SOURCE_UNREACHABLE})
_NOT_FOUND = 404
# torrent-downloader's /health reports whether qBittorrent is bound to an
# accepted VPN interface; the gateway surfaces it, the downloader enforces it.
_VPN_BOUND_KEY = "vpn_interface_bound"


def _search_params(query: str, scope: TorrentSearchScope, alt_query: str | None) -> dict[str, Any]:
    """The query parameters a torrent search and its progress read share."""
    params: dict[str, Any] = {"query": query, "media_type": scope.media_type.value}
    if alt_query:
        params["alt_query"] = alt_query
    if scope.season is not None:
        params["season"] = scope.season
    if scope.episode is not None:
        params["episode"] = scope.episode
    return params


def miss_reason(body: Any) -> MissReason | None:
    """Why there is no copy. ``None`` when it is not said, or not known here."""
    try:
        return NoCandidateResponse.model_validate(body).reason
    except ValidationError:
        return None


_QUERY_TRUE = "true"
_QUERY_FALSE = "false"


_PICK_WAIT_SECONDS = 300.0
_PICK_SEARCHES_MAX = 6
_PICK_MARGIN_SECONDS = 60.0
"""A pick searches up to three patterns for each of two spellings, each for up to
the search timeout. Giving up sooner would stop a show at the same place on
every check."""

EXCLUDED_MAX = 50
"""The downloader takes no more in one pick."""


class TorrentDownloaderClient(DownstreamClient):
    """Wraps the torrent-downloader REST surface the orchestrator depends on."""

    def __init__(self) -> None:
        super().__init__(
            name="torrent-downloader",
            base_url=config.torrent_downloader_url or "",
            api_key=config.torrent_downloader_api_key,
        )
        self._search_pace = SearchPace()

    async def vpn_bound(self) -> bool:
        """Whether the downloader reports qBittorrent bound to an accepted VPN
        interface. Unreachable, erroring or silent on the flag all read as
        unbound."""
        body = await self.health()
        return isinstance(body, dict) and bool(body.get(_VPN_BOUND_KEY))

    async def search_tmdb(self, query: str) -> Any:
        return await self.get(f"{API_PREFIX}/search/tmdb", params={"query": query})

    async def tmdb_detail(self, media_type: MediaType, tmdb_id: int) -> Any:
        return await self.get(f"{API_PREFIX}/search/tmdb/{media_type.value}/{tmdb_id}")

    async def series_episodes(self, tmdb_id: int) -> SeriesEpisodesResponse:
        body = await self.get(
            f"{API_PREFIX}/search/tmdb/{MediaType.SHOW.value}/{tmdb_id}/episodes",
            relay=_DISCOVER_RELAYED,
        )
        return SeriesEpisodesResponse.model_validate(body)

    async def episode_groups(self, tmdb_id: int) -> EpisodeGroupsResponse:
        body = await self.get(
            f"{API_PREFIX}/search/tmdb/{MediaType.SHOW.value}/{tmdb_id}/episode-groups",
            relay=_DISCOVER_RELAYED,
        )
        return EpisodeGroupsResponse.model_validate(body)

    async def movie_availability(self, tmdb_id: int) -> MovieAvailability:
        """When the movie is in cinemas and out at home."""
        body = await self.request(
            "GET",
            f"{API_PREFIX}/discover/{MediaType.MOVIE.value}/{tmdb_id}/availability",
            relay=_LOOKUP_RELAYED,
        )
        return MovieAvailability.model_validate(body)

    async def show_origin(self, tmdb_id: int) -> ShowOrigin:
        body = await self.request(
            "GET", f"{API_PREFIX}/search/tmdb/{MediaType.SHOW.value}/{tmdb_id}/origin"
        )
        return ShowOrigin.model_validate(body)

    async def show_numbering(self, tmdb_id: int, group: str) -> ShowNumbering:
        """The show's map from TMDB numbering to release-season and absolute numbers."""
        body = await self.request(
            "GET",
            f"{API_PREFIX}/search/tmdb/{MediaType.SHOW.value}/{tmdb_id}/numbering",
            params={"group": group},
        )
        return ShowNumbering.model_validate(body)

    async def videos(
        self, media_type: MediaType, tmdb_id: int, *, season: int | None = None
    ) -> VideosResponse:
        params = {"season": season} if season is not None else None
        body = await self.get(
            f"{API_PREFIX}/search/tmdb/{media_type.value}/{tmdb_id}/videos",
            params=params,
            relay=_DISCOVER_RELAYED,
        )
        return VideosResponse.model_validate(body)

    async def title_detail(self, media_type: MediaType, tmdb_id: int) -> TitleDetail:
        body = await self.get(
            f"{API_PREFIX}/search/tmdb/{media_type.value}/{tmdb_id}/full", relay=_LOOKUP_RELAYED
        )
        return TitleDetail.model_validate(body)

    async def person_detail(self, person_id: int) -> PersonDetail:
        body = await self.get(f"{API_PREFIX}/search/tmdb/person/{person_id}", relay=_LOOKUP_RELAYED)
        return PersonDetail.model_validate(body)

    async def suggest(self, query: str, kind: SuggestKind) -> SuggestionsResponse:
        body = await self.get(
            f"{API_PREFIX}/search/tmdb/suggest",
            params={"query": query, "kind": kind.value},
            relay=_DISCOVER_RELAYED,
        )
        return SuggestionsResponse.model_validate(body)

    async def search_people(self, query: str, page: int) -> PeopleSearchResponse:
        body = await self.get(
            f"{API_PREFIX}/search/tmdb/people",
            params={"query": query, "page": page},
            relay=_DISCOVER_RELAYED,
        )
        return PeopleSearchResponse.model_validate(body)

    async def discover(
        self,
        media_type: MediaType,
        *,
        genre: int | None = None,
        listing: DiscoverList | None = None,
        page: int | None = None,
    ) -> DiscoverResponse:
        """Trending titles, a list, or a genre."""
        params: dict[str, Any] = {}
        if listing is not None:
            params["list"] = listing.value
        if genre is not None:
            params["genre"] = genre
        if page is not None:
            params["page"] = page
        body = await self.get(
            f"{API_PREFIX}/discover/{media_type.value}", params=params, relay=_DISCOVER_RELAYED
        )
        return DiscoverResponse.model_validate(body)

    async def discover_genres(self, media_type: MediaType) -> GenresResponse:
        body = await self.get(
            f"{API_PREFIX}/discover/{media_type.value}/genres", relay=_DISCOVER_RELAYED
        )
        return GenresResponse.model_validate(body)

    async def search_torrents(
        self,
        query: str,
        scope: TorrentSearchScope,
        *,
        alt_query: str | None = None,
        title: str | None = None,
        year: int | None = None,
    ) -> Any:
        """``title`` and ``year`` only mark which results are for that title."""
        params = _search_params(query, scope, alt_query)
        if title:
            params["title"] = title
        if year is not None:
            params["year"] = year
        return await self.get(f"{API_PREFIX}/search/torrents", params=params)

    async def search_progress(
        self, query: str, scope: TorrentSearchScope, *, alt_query: str | None = None
    ) -> Any:
        """Where the search ``search_torrents`` would run with the same
        parameters stands; cheap to poll, the downloader never calls qBittorrent."""
        return await self.get(
            f"{API_PREFIX}/search/torrents/progress",
            params=_search_params(query, scope, alt_query),
        )

    async def pick_torrent(
        self,
        query: str,
        *,
        resolution: str,
        min_seeders: int | None = None,
        media_type: MediaType = MediaType.SHOW,
        season: int | None = None,
        episode: int | None = None,
        timeout_seconds: int | None = None,
        absolute: int | None = None,
        prefer_multi_audio: bool = False,
        quality: ReleaseQuality = ReleaseQuality.HOME,
        title: str | None = None,
        year: int | None = None,
        fallback: bool | None = None,
        exclude: Sequence[str] = (),
        tmdb_id: int | None = None,
        aired: date | None = None,
        whole_series_of: int | None = None,
        on_miss: Callable[[MissReason], None] | None = None,
        lower_quality: bool = False,
        any_seeders: bool = False,
    ) -> Any:
        """The downloader's automatic pick: a movie, one episode, a season's
        pack when ``episode`` is unset, or all ``whole_series_of`` seasons. A bare
        torrent result, or ``None`` when it answers 404 ``NO_CANDIDATE``.
        ``timeout_seconds`` makes that one search wait longer. ``absolute``
        also admits fansub names carrying it;
        ``prefer_multi_audio`` ranks dual audio first. ``title`` and ``year``
        refuse a release of another title; ``fallback`` decides about a lower
        resolution instead of the downloader's setting. ``exclude`` are the
        hashes and release names of copies that failed. ``tmdb_id`` tells a show
        from others of its name, and ``aired`` refuses older uploads. ``on_miss`` is
        told why there is no copy. ``lower_quality`` and ``any_seeders`` are only for
        what an admin asked for. Any other failure
        (qBittorrent down, unreachable) raises as usual."""
        params: dict[str, Any] = {
            "query": query,
            "media_type": media_type.value,
            "resolution": resolution,
            "quality": quality.value,
        }
        optional = {
            "min_seeders": min_seeders,
            "title": title,
            "year": year,
            "tmdb_id": tmdb_id,
            "aired": aired.isoformat() if aired is not None else None,
            "whole_series_of": whole_series_of,
        }
        params |= {key: value for key, value in optional.items() if value is not None}
        if fallback is not None:
            params["fallback"] = _QUERY_TRUE if fallback else _QUERY_FALSE
        if season is not None:
            params["season"] = season
        if episode is not None:
            params["episode"] = episode
        if timeout_seconds is not None:
            params["timeout_seconds"] = timeout_seconds
        if absolute is not None:
            params["absolute"] = absolute
        if lower_quality:
            params["lower_quality"] = _QUERY_TRUE
        if any_seeders:
            params["any_seeders"] = _QUERY_TRUE
        if prefer_multi_audio:
            params["prefer_multi_audio"] = _QUERY_TRUE
        if exclude:
            params["exclude"] = list(dict.fromkeys(exclude))[:EXCLUDED_MAX]

        def note_miss(body: Any) -> None:
            reason = miss_reason(body)
            if on_miss is not None and reason is not None:
                on_miss(reason)

        await self._search_pace.turn()
        return await self.request(
            "GET",
            f"{API_PREFIX}/search/torrents/pick",
            params=params,
            accept=(_NOT_FOUND,),
            on_accepted=note_miss,
            wait_seconds=max(
                _PICK_WAIT_SECONDS,
                (timeout_seconds or 0) * _PICK_SEARCHES_MAX + _PICK_MARGIN_SECONDS,
            ),
        )

    async def download(self, *, source_url: str, media_type: MediaType, tmdb_id: int) -> Any:
        return await self.post(
            f"{API_PREFIX}/download",
            json={
                "source_url": source_url,
                "media_type": media_type.value,
                "tmdb_id": tmdb_id,
            },
            relay=_DOWNLOAD_RELAYED,
        )

    async def settings(self) -> Any:
        return await self.get(f"{API_PREFIX}/settings")

    async def set_setting(self, key: str, value: Any) -> Any:
        return await self.put(f"{API_PREFIX}/settings/{key}", json={"value": value})

    async def reset_setting(self, key: str) -> Any:
        return await self.delete(f"{API_PREFIX}/settings/{key}", accept=(404, 422))

    async def clear_search_cache(self) -> Any:
        return await self.delete(f"{API_PREFIX}/cache")

    async def transfers(self) -> Any:
        return await self.get(f"{API_PREFIX}/transfers")

    async def transfer_info(self, torrent_hash: str) -> Any:
        # Informational: the downloader's diskcache entry for this hash. It is
        # gone after a cache wipe, so 404 returns None rather than failing.
        return await self.request(
            "GET", f"{API_PREFIX}/transfers/{torrent_hash}/info", accept=(404,)
        )

    async def stop_seeding(self) -> Any:
        # torrent-downloader stops ALL seeding torrents; it takes no body. Safe
        # to repeat (stopping an already-stopped torrent is a no-op), so the
        # STOP_SEEDING step stays idempotent.
        return await self.post(f"{API_PREFIX}/transfers/stop-seeding")

    async def resume_transfer(self, torrent_hash: str) -> Any:
        return await self.post(f"{API_PREFIX}/transfers/{torrent_hash}/resume")

    async def remove_transfer(self, torrent_hash: str, *, delete_files: bool = False) -> Any:
        # Drops qBittorrent's handle once the pipeline owns the files (or, for a
        # delete, the data too). A 404 means it is already gone, which is the
        # wanted state either way.
        path = f"{API_PREFIX}/transfers/{torrent_hash}"
        if delete_files:
            path += "?delete_files=true"
        return await self.delete(path, accept=(404,))

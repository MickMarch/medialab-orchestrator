"""Client for the medialab-jellyfin worker service."""

from __future__ import annotations

from typing import Any

from medialab_contracts import (
    API_PREFIX,
    LibraryEpisodesResponse,
    LibraryFilesResponse,
    LibraryListingResponse,
    LibraryTitlesResponse,
    LibraryTmdbIdsResponse,
    MediaType,
    PlayState,
    PlayStatesResponse,
    PlayStatesRestoreRequest,
    PlayStatesRestoreResult,
)

from medialab_orchestrator.clients.base import DownstreamClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import ErrorCode

_SCAN_UPDATE_TYPE_CREATED = "Created"
_RELAYED = frozenset({ErrorCode.TITLE_NOT_FOUND})


class JellyfinClient(DownstreamClient):
    """Wraps the medialab-jellyfin REST surface the orchestrator depends on."""

    def __init__(self) -> None:
        super().__init__(
            name="medialab-jellyfin",
            base_url=config.medialab_jellyfin_url or "",
            api_key=config.medialab_jellyfin_api_key,
        )

    async def register_path(self, *, media_type: MediaType, path: str) -> Any:
        # Idempotent: registering an already-known path is safe to repeat.
        return await self.post(
            f"{API_PREFIX}/library/paths",
            json={
                "media_type": media_type.value,
                "path": path,
                "refresh_library": False,
            },
        )

    async def scan(self, *, path: str, update_type: str = _SCAN_UPDATE_TYPE_CREATED) -> Any:
        # Idempotent: a repeat scan of the same path is safe.
        return await self.post(
            f"{API_PREFIX}/library/scan",
            json={"path": path, "update_type": update_type},
        )

    async def library_tmdb_ids(self, media_type: MediaType) -> LibraryTmdbIdsResponse:
        body = await self.get(
            f"{API_PREFIX}/library/tmdb-ids", params={"media_type": media_type.value}
        )
        return LibraryTmdbIdsResponse.model_validate(body)

    async def library_episodes(self, tmdb_id: int) -> LibraryEpisodesResponse:
        body = await self.get(f"{API_PREFIX}/library/episodes", params={"tmdb_id": tmdb_id})
        return LibraryEpisodesResponse.model_validate(body)

    async def library_titles(self, *, details: bool = False) -> LibraryTitlesResponse:
        params = {"details": "true"} if details else None
        body = await self.get(f"{API_PREFIX}/library/titles", params=params)
        return LibraryTitlesResponse.model_validate(body)

    async def library_title_files(self, item_id: str) -> LibraryFilesResponse:
        body = await self.get(f"{API_PREFIX}/library/titles/{item_id}/files", relay=_RELAYED)
        return LibraryFilesResponse.model_validate(body)

    async def library_files_of_all(self) -> LibraryListingResponse:
        return LibraryListingResponse.model_validate(await self.get(f"{API_PREFIX}/library/files"))

    async def play_states(self, item_id: str) -> PlayStatesResponse:
        path = f"{API_PREFIX}/library/titles/{item_id}/play-states"
        return PlayStatesResponse.model_validate(await self.get(path, relay=_RELAYED))

    async def restore_play_states(
        self, item_id: str, states: list[PlayState]
    ) -> PlayStatesRestoreResult:
        path = f"{API_PREFIX}/library/titles/{item_id}/play-states"
        body = PlayStatesRestoreRequest(states=states).model_dump(mode="json")
        return PlayStatesRestoreResult.model_validate(await self.post(path, json=body))

    async def library_poster(self, item_id: str) -> tuple[bytes, str]:
        """The image and its content type."""
        response = await self.send(
            "GET", f"{API_PREFIX}/library/titles/{item_id}/poster", relay=_RELAYED
        )
        if response is None:
            return b"", ""
        return response.content, response.headers.get("Content-Type", "")

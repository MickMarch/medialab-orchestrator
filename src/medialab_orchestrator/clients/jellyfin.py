"""Client for the medialab-jellyfin worker service."""

from __future__ import annotations

from typing import Any, Protocol

from medialab_contracts import (
    API_PREFIX,
    JellyfinAccount,
    JellyfinAccountsResponse,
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
    SignInRequest,
)

from medialab_orchestrator.clients.base import DownstreamClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import ErrorCode

_SCAN_UPDATE_TYPE_CREATED = "Created"
SCAN_UPDATE_DELETED = "Deleted"
_RELAYED = frozenset({ErrorCode.TITLE_NOT_FOUND})
_PICTURE_RELAYED = frozenset({ErrorCode.ACCOUNT_NOT_FOUND, ErrorCode.NOT_A_PICTURE})


class OnScan(Protocol):
    def __call__(self, *, is_deletion: bool) -> None: ...


class JellyfinClient(DownstreamClient):
    """Wraps the medialab-jellyfin REST surface the orchestrator depends on."""

    def __init__(self) -> None:
        super().__init__(
            name="medialab-jellyfin",
            base_url=config.medialab_jellyfin_url or "",
            api_key=config.medialab_jellyfin_api_key,
        )
        self.on_scan: OnScan | None = None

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
        # Before as well: the files are changed already, and telling can take a while.
        self._tell_of_scan(update_type)
        try:
            return await self.post(
                f"{API_PREFIX}/library/scan",
                json={"path": path, "update_type": update_type},
            )
        finally:
            self._tell_of_scan(update_type)

    def _tell_of_scan(self, update_type: str) -> None:
        if self.on_scan is not None:
            self.on_scan(is_deletion=update_type == SCAN_UPDATE_DELETED)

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

    async def check_account(self, request: SignInRequest) -> JellyfinAccount:
        """Whose name and password these are. Raises ``SIGN_IN_REFUSED``."""
        body = await self.post(
            f"{API_PREFIX}/accounts/check",
            json=request.model_dump(mode="json"),
            relay=frozenset({ErrorCode.SIGN_IN_REFUSED}),
        )
        return JellyfinAccount.model_validate(body)

    async def accounts(self) -> list[JellyfinAccount]:
        body = await self.get(f"{API_PREFIX}/accounts")
        return JellyfinAccountsResponse.model_validate(body).accounts

    async def account_picture(self, account_id: str) -> tuple[bytes, str]:
        """The image and its content type."""
        response = await self.send("GET", _picture_path(account_id), relay=_PICTURE_RELAYED)
        assert response is not None
        return response.content, response.headers.get("Content-Type", "")

    async def save_account_picture(self, account_id: str, raw: bytes) -> JellyfinAccount:
        response = await self.send(
            "PUT", _picture_path(account_id), content=raw, relay=_PICTURE_RELAYED
        )
        assert response is not None
        return JellyfinAccount.model_validate(response.json())

    async def remove_account_picture(self, account_id: str) -> None:
        await self.delete(_picture_path(account_id))


def _picture_path(account_id: str) -> str:
    return f"{API_PREFIX}/accounts/{account_id}/picture"

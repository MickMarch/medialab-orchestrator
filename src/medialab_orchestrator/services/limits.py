"""What a general user may add without asking: so much for one title, while so much
of the disk stays free. An admin decides about the rest.

The size is that of the download that was found; before that nobody knows it.
"""

from __future__ import annotations

import asyncio
import shutil
from typing import Any

from medialab_contracts import LimitReason, MediaType, Role, WatchlistItem

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.progress import AWAITING_DOWNLOAD, index_transfers
from medialab_orchestrator.services.storage import BYTES_PER_GB
from medialab_orchestrator.store import JobStore, PipelineJob
from medialab_orchestrator.store.household import HouseholdStore
from medialab_orchestrator.store.limit_requests import LimitRequest, LimitRequestStore

_SIZE_KEY = "size"
_PROGRESS_KEY = "progress"


class OverLimitError(Exception):
    """The next download would pass a limit; an admin was asked."""


class Limits:
    def __init__(self, *, store: JobStore, torrent_client: TorrentDownloaderClient) -> None:
        self._store = store
        self._torrent = torrent_client
        self._people = HouseholdStore(store)
        self.requests = LimitRequestStore(store)

    def apply_to(self, owner_id: str | None) -> bool:
        """Not to an admin, nor to what belongs to nobody."""
        return owner_id is not None and self._people.role_of(owner_id) is not Role.ADMIN

    async def passed_by(
        self,
        owner_id: str,
        media_type: MediaType,
        tmdb_id: int,
        size_bytes: int,
        *,
        replaces: PipelineJob | None = None,
    ) -> LimitReason | None:
        """The limit that this download would pass, if any. Create its job without
        waiting for anything else, so that the next one counts it. The one it
        ``replaces`` was counted already: whole for the title, and for the disk only
        what it would still have taken."""
        transfers = await self._transfers()
        free = await asyncio.to_thread(_free_bytes)
        added = self._store.bytes_added(owner_id, media_type, tmdb_id)
        old_hash = replaces.torrent_hash if replaces is not None else None
        counted = (replaces.size_bytes or 0) if replaces is not None and old_hash else 0
        if added + max(size_bytes - counted, 0) > int(config.limit_request_gb) * BYTES_PER_GB:
            return LimitReason.SIZE
        others = {key: value for key, value in transfers.items() if key != old_hash}
        left = None if free is None else free - self._still_to_come(others) - size_bytes
        if left is not None and left < int(config.limit_free_disk_gb) * BYTES_PER_GB:
            return LimitReason.DISK
        return None

    async def is_kept(self, request: LimitRequest) -> bool:
        """Whether this download may start. If not, an admin is asked."""
        reason = await self.passed_by(
            request.owner_id, request.media_type, request.tmdb_id, request.size_bytes
        )
        if reason is None:
            return True
        self.requests.ask(request._replace(reason=reason))
        app_logger.info(
            "%s waits for an admin: %.0f GB would pass the %s limit",
            request.title,
            request.size_bytes / BYTES_PER_GB,
            reason.value,
        )
        return False

    async def is_rest_kept(
        self, item: WatchlistItem, *, is_allowed: bool, size_bytes: int, asks_admin: bool = True
    ) -> bool:
        """The same for the next download of a title on the list. Without
        ``asks_admin`` it only tells, for a download that has smaller parts."""
        owner_id = item.added_by.id if item.added_by is not None else None
        if owner_id is None or is_allowed or not self.apply_to(owner_id):
            return True
        if not asks_admin:
            passed = await self.passed_by(owner_id, item.media_type, item.tmdb_id, size_bytes)
            return passed is None
        return await self.is_kept(
            LimitRequest(
                media_type=item.media_type,
                tmdb_id=item.tmdb_id,
                season=None,
                episode=None,
                is_listed=True,
                title=item.title,
                year=int(item.year) if item.year and item.year.isdecimal() else None,
                owner_id=owner_id,
                reason=LimitReason.SIZE,
                size_bytes=size_bytes,
            )
        )

    async def _transfers(self) -> dict[str, dict[str, Any]]:
        try:
            return index_transfers(await self._torrent.transfers())
        except AppException as exc:
            app_logger.warning("Running downloads not counted by progress: %s", exc.detail)
            return {}

    def _still_to_come(self, transfers: dict[str, dict[str, Any]]) -> float:
        """What the downloads that run will still take."""
        running = sum(
            int(t.get(_SIZE_KEY) or 0) * (1 - float(t.get(_PROGRESS_KEY) or 0))
            for t in transfers.values()
        )
        # Sent a moment ago, or not counted above.
        unseen = sum(
            job.size_bytes or 0
            for job in self._store.list_jobs()
            if job.status in AWAITING_DOWNLOAD and (job.torrent_hash or "") not in transfers
        )
        return running + unseen


def _free_bytes() -> int | None:
    """``None`` when the disk cannot be read; then no download can be placed anyway."""
    try:
        return shutil.disk_usage(config.media_mount_path).free
    except OSError as exc:
        app_logger.warning("Free disk space not known: %s", exc)
        return None

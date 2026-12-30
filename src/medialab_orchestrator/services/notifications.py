"""The updates as the page shows them, each with a poster where there is one."""

import asyncio

from medialab_contracts import MediaType, Notification

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.store.notifications import NotificationStore

# A finished download brings no poster. The rest is looked up on later visits.
_POSTERS_PER_VISIT = 10
_POSTER_TIMEOUT_SECONDS = 3.0


async def notifications_with_posters(
    store: NotificationStore, torrent: TorrentDownloaderClient
) -> list[Notification]:
    found = store.list()
    missing = dict.fromkeys(
        (update.media_type, update.tmdb_id)
        for update in found
        if update.poster_path is None and update.tmdb_id is not None
    )
    wanted = list(missing)[:_POSTERS_PER_VISIT]
    if not wanted:
        return found

    async def look_up(media_type: MediaType, tmdb_id: int) -> bool:
        try:
            async with asyncio.timeout(_POSTER_TIMEOUT_SECONDS):
                detail = await torrent.title_detail(media_type, tmdb_id)
        except (AppException, TimeoutError) as exc:
            app_logger.info("No poster for %s %s: %s", media_type.value, tmdb_id, exc)
            return False
        if detail.poster_path:
            store.set_poster(media_type, tmdb_id, detail.poster_path)
        return bool(detail.poster_path)

    any_new = await asyncio.gather(*(look_up(*key) for key in wanted))
    return store.list() if any(any_new) else found

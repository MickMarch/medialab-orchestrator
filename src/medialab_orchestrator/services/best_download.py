"""One-tap download: the best release at the preferred resolution, at once. A
lower one is only offered, since nothing is upgraded later and the user is
there to answer. ``pick_resolution_fallback`` is for picks nobody sees."""

from __future__ import annotations

from typing import Any

from medialab_contracts import (
    BestDownloadRequest,
    BestDownloadResult,
    DownloadOffer,
    MediaType,
)

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.services.copies import LibraryCopies
from medialab_orchestrator.services.download import create_submitted_job, pick_request, submit_job
from medialab_orchestrator.services.movies import movie_query, note_submitted
from medialab_orchestrator.store import JobStore, WatchlistStore


def preferred_resolution(request: BestDownloadRequest, watchlist: WatchlistStore) -> str:
    """The one chosen for this title on the list, else the general one."""
    item = watchlist.get(request.media_type, request.tmdb_id)
    options = (item.movie or item.follow) if item is not None else None
    return options.resolution if options is not None else str(config.preferred_resolution)


async def download_best(
    request: BestDownloadRequest,
    *,
    store: JobStore,
    watchlist: WatchlistStore,
    torrent: TorrentDownloaderClient,
    copies: LibraryCopies,
) -> BestDownloadResult:
    replaces = await copies.to_replace(request.media_type, request.tmdb_id, request.existing)
    resolution = preferred_resolution(request, watchlist)

    async def pick(*, fallback: bool) -> dict[str, Any] | None:
        is_movie = request.media_type is MediaType.MOVIE
        query = movie_query(request.title, request.year) if is_movie else request.title
        return await torrent.pick_torrent(
            query,
            media_type=request.media_type,
            season=request.season,
            episode=request.episode,
            resolution=resolution,
            title=request.title,
            year=request.year,
            fallback=fallback,
        )

    found = await pick(fallback=False)
    if found is not None:
        download = pick_request(
            found,
            media_type=request.media_type,
            tmdb_id=request.tmdb_id,
            season=request.season,
            episode=request.episode,
        )
        job = create_submitted_job(store, download, replaces=replaces)
        job = await submit_job(job, download, store=store, torrent=torrent, refuse_known=True)
        note_submitted(watchlist, job)
        return BestDownloadResult(
            resolution=resolution, job_id=job.id, release_name=job.release_name
        )
    lower = await pick(fallback=True)
    offer = None
    if lower is not None:
        offer = DownloadOffer(
            release_name=lower["fileName"],
            source_url=lower["fileUrl"],
            resolution=lower["resolution"],
            size_bytes=lower["fileSize"],
            seeders=lower["nbSeeders"],
        )
    return BestDownloadResult(resolution=resolution, offer=offer)

"""One-tap download: the best release at the preferred resolution, at once. A
lower one is only offered, since nothing is upgraded later and the user is
there to answer. ``pick_resolution_fallback`` is for picks nobody sees."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from medialab_contracts import (
    BestDownloadRequest,
    BestDownloadResult,
    DownloadOffer,
    ExistingCopy,
    LimitReason,
    MediaType,
    MissReason,
    MovieAvailability,
)

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services.copies import ALREADY_THERE, LibraryCopies
from medialab_orchestrator.services.download import (
    bad_releases,
    create_submitted_job,
    pick_request,
    pick_size,
    submit_job,
)
from medialab_orchestrator.services.limits import Limits
from medialab_orchestrator.services.metadata import resolve_title_year
from medialab_orchestrator.services.movies import is_not_out_yet, movie_query, note_submitted
from medialab_orchestrator.services.numbering import (
    fetch_numbering,
    numbering_group,
)
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob, WatchlistStore
from medialab_orchestrator.store.limit_requests import LimitRequest


def preferred_resolution(request: BestDownloadRequest, watchlist: WatchlistStore) -> str:
    """The one chosen for this title on the list, else the general one."""
    item = watchlist.get(request.media_type, request.tmdb_id)
    options = (item.movie or item.follow) if item is not None else None
    return options.resolution if options is not None else str(config.preferred_resolution)


async def _availability(torrent: TorrentDownloaderClient, tmdb_id: int) -> MovieAvailability:
    """No dates when TMDB cannot tell: the user asked, so that is no reason to refuse."""
    try:
        return await torrent.movie_availability(tmdb_id)
    except AppException:
        return MovieAvailability()


@dataclass(frozen=True)
class CopySearch:
    """The automatic pick for one movie, season or episode."""

    torrent: TorrentDownloaderClient
    request: BestDownloadRequest
    year: int | None
    resolution: str
    season: int | None
    episode: int | None
    absolute: int | None
    wrong: Sequence[str]
    """Releases that are not this title, or that nobody shares."""

    @classmethod
    async def of(
        cls,
        request: BestDownloadRequest,
        *,
        year: int | None,
        resolution: str,
        store: JobStore,
        watchlist: WatchlistStore,
        torrent: TorrentDownloaderClient,
    ) -> CopySearch:
        """``episode`` is numbered as TMDB does, and searched as releases do."""
        season, episode, absolute = request.season, request.episode, None
        wrong = bad_releases(
            store, request.media_type, request.tmdb_id, season=season, episode=episode
        )
        if request.media_type is MediaType.SHOW and season is not None and episode is not None:
            item = watchlist.get(MediaType.SHOW, request.tmdb_id)
            group = numbering_group(item.follow if item is not None else None)
            numbering = await fetch_numbering(torrent, request.tmdb_id, group)
            number = numbering.for_canonical(season, episode) if numbering is not None else None
            if number is not None and numbering is not None and numbering.is_mapped:
                absolute = number.absolute
                season, episode = number.release_season, number.release_episode
        return cls(torrent, request, year, resolution, season, episode, absolute, wrong)

    async def pick(
        self, *, fallback: bool, exclude: Sequence[str] = (), **more: Any
    ) -> dict[str, Any] | None:
        title = self.request.title
        is_movie = self.request.media_type is MediaType.MOVIE
        return await self.torrent.pick_torrent(
            movie_query(title, self.year) if is_movie else title,
            media_type=self.request.media_type,
            season=self.season,
            episode=self.episode,
            absolute=self.absolute,
            resolution=self.resolution,
            title=title,
            year=self.year,
            tmdb_id=self.request.tmdb_id,
            fallback=fallback,
            exclude=list(dict.fromkeys([*self.wrong, *exclude])),
            **more,
        )


async def download_best(
    request: BestDownloadRequest,
    *,
    store: JobStore,
    watchlist: WatchlistStore,
    torrent: TorrentDownloaderClient,
    copies: LibraryCopies,
    limits: Limits,
    owner_id: str | None = None,
    is_simple: bool = False,
    is_allowed: bool = False,
    on_miss: Callable[[MissReason], None] | None = None,
    is_wanted: Callable[[PipelineJob], bool] | None = None,
) -> BestDownloadResult:
    """``is_simple`` is for a general user, who chooses nothing: a lower resolution
    is taken at once, a copy in the library stays, and the limits count unless
    ``is_allowed``. ``on_miss`` is told why there is no copy, and
    ``is_wanted`` is asked before the download starts."""
    if is_simple:
        request = request.model_copy(update={"existing": ExistingCopy.ASK})
    try:
        replaces = await copies.to_replace(request.media_type, request.tmdb_id, request.existing)
    except AppException as exc:
        if is_simple and exc.code is ErrorCode.COPY_IN_LIBRARY:
            # The other code would offer to keep both or replace it, which is for admins.
            raise AppException(
                status_code=exc.status_code, code=ErrorCode.ALREADY_DOWNLOADED, detail=ALREADY_THERE
            ) from exc
        raise
    resolution = preferred_resolution(request, watchlist)

    year = request.year
    if request.media_type is MediaType.MOVIE:
        if is_not_out_yet(await _availability(torrent, request.tmdb_id)):
            return BestDownloadResult(resolution=resolution, not_out_yet=True)
        if year is None:
            # Without it an older film of the same name would do too.
            _, year = await resolve_title_year(torrent, request.media_type, request.tmdb_id)
            if not year:
                return BestDownloadResult(resolution=resolution)
    search = await CopySearch.of(
        request,
        year=year,
        resolution=resolution,
        store=store,
        watchlist=watchlist,
        torrent=torrent,
    )
    found = await search.pick(fallback=False, on_miss=on_miss)
    if found is None and is_simple:
        found = await search.pick(fallback=True, on_miss=on_miss)
    if found is not None:
        size = pick_size(found)
        if is_simple and not is_allowed and owner_id is not None:
            wish = LimitRequest(
                media_type=request.media_type,
                tmdb_id=request.tmdb_id,
                season=request.season,
                episode=request.episode,
                is_listed=False,
                title=request.title,
                year=year,
                owner_id=owner_id,
                reason=LimitReason.SIZE,
                size_bytes=size,
            )
            if not await limits.is_kept(wish):
                return BestDownloadResult(resolution=resolution, waits_for_admin=True)
        download = pick_request(
            found,
            media_type=request.media_type,
            tmdb_id=request.tmdb_id,
            season=request.season,
            episode=request.episode,
        )
        job = create_submitted_job(
            store, download, replaces=replaces, added_by=owner_id, size_bytes=size, is_picked=True
        )
        own = job
        job = await submit_job(
            job,
            download,
            store=store,
            torrent=torrent,
            refuse_known=True,
            is_wanted=None if is_wanted is None else lambda: is_wanted(own),
        )
        if job.status is not JobStatus.DISMISSED:
            note_submitted(watchlist, job)
        return BestDownloadResult(
            resolution=resolution, job_id=job.id, release_name=job.release_name
        )
    lower = None if is_simple else await search.pick(fallback=True)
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

"""Another copy for a download that is stuck: the best one that did not fail before."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from medialab_contracts import BestDownloadRequest, MediaType, ReleaseQuality

from medialab_orchestrator.core.deps import AppContext
from medialab_orchestrator.schemas.jobs import DownloadRequest
from medialab_orchestrator.services.attention import never_started
from medialab_orchestrator.services.best_download import CopySearch, preferred_resolution
from medialab_orchestrator.services.download import (
    marks_of,
    pick_request,
    pick_size,
)
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.metadata import resolve_title_year
from medialab_orchestrator.services.redo import redo_job
from medialab_orchestrator.store import JobStatus, PipelineJob


class NoOtherCopyError(Exception):
    def __init__(self) -> None:
        super().__init__("No other good copy can be found right now.")


class OtherCopyTooLargeError(Exception):
    def __init__(self) -> None:
        super().__init__("The only other copy is larger than you may add.")


def failed_for(
    ctx: AppContext, media_type: MediaType, tmdb_id: int, season: int | None, episode: int | None
) -> list[str]:
    """The copies of something that is not there and came to nothing."""
    jobs = [
        job
        for job in ctx.store.list_jobs_for_title(media_type, tmdb_id)
        if (job.season, job.episode) == (season, episode) and not job.placed_paths
    ]
    replaced = ctx.store.redone_by(job.id for job in jobs)
    return marks_of(
        job
        for job in jobs
        if job.status in (JobStatus.NEEDS_ATTENTION, JobStatus.DISMISSED)
        or (job.status is JobStatus.DELETED and job.id in replaced)
    )


def failed_copies(ctx: AppContext, stuck: PipelineJob) -> tuple[list[str], list[str]]:
    """The hash and the name of every copy of the same that came to nothing, and the
    same without the copies that never started, which can still be good."""
    jobs = [
        job
        for job in ctx.store.list_jobs_for_title(stuck.media_type, stuck.tmdb_id)
        if (job.season, job.episode) == (stuck.season, stuck.episode) and not job.placed_paths
    ]
    replaced = ctx.store.redone_by(job.id for job in jobs)
    failed = [
        job
        for job in jobs
        if job.id == stuck.id
        or job.status in (JobStatus.NEEDS_ATTENTION, JobStatus.DISMISSED)
        # What was only called off did not fail.
        or (job.status is JobStatus.DELETED and job.id in replaced)
    ]
    return marks_of(failed), marks_of(job for job in failed if not never_started(job))


async def _best(
    search: CopySearch, quality: ReleaseQuality, excluded: Iterable[list[str]]
) -> dict[str, Any] | None:
    for exclude in excluded:
        for fallback in (False, True):
            found = await search.pick(fallback=fallback, quality=quality, exclude=exclude)
            if found is not None:
                return found
    return None


@dataclass(frozen=True)
class OtherCopy:
    download: DownloadRequest
    size_bytes: int | None
    is_capture: bool


async def try_another_copy(
    ctx: AppContext, asker: Asker, stuck: PipelineJob, *, title: str
) -> PipelineJob:
    """Its replacement. A general user stays within their limits."""
    copy = await find_other_copy(ctx, stuck, title=title, owner_id=asker.id)
    # It may have been dealt with, or have recovered, during the search.
    current = ctx.store.get_job_by_id(stuck.id)
    return await take_its_place(ctx, current, copy, is_users_try=not asker.is_admin)


async def find_other_copy(
    ctx: AppContext, stuck: PipelineJob, *, title: str, owner_id: str | None
) -> OtherCopy:
    """The best one that did not fail before, within the limits of ``owner_id``
    unless an admin allowed the rest of the title."""
    known, found_year = await resolve_title_year(ctx.torrent, stuck.media_type, stuck.tmdb_id)
    year = found_year or None  # TMDB has no date for some movies
    request = BestDownloadRequest(
        media_type=stuck.media_type,
        tmdb_id=stuck.tmdb_id,
        title=known or title,
        year=year,
        season=stuck.season,
        episode=stuck.episode,
    )
    search = await CopySearch.of(
        request,
        year=year,
        resolution=preferred_resolution(request, ctx.watchlist),
        store=ctx.store,
        watchlist=ctx.watchlist,
        torrent=ctx.torrent,
    )
    is_cam = (
        stuck.media_type is MediaType.MOVIE
        and ctx.watchlist.movie_jobs(stuck.tmdb_id).cam_job_id == stuck.id
    )
    quality = ReleaseQuality.CAPTURE if is_cam else ReleaseQuality.HOME
    all_failed, surely_bad = failed_copies(ctx, stuck)
    excluded = [all_failed] if all_failed == surely_bad else [all_failed, surely_bad]
    found = await _best(search, quality, excluded)
    if found is None:
        raise NoOtherCopyError
    size = pick_size(found)
    is_allowed = ctx.watchlist.is_rest_allowed(stuck.media_type, stuck.tmdb_id)
    if owner_id is not None and not is_allowed and ctx.limits.apply_to(owner_id):
        passed = await ctx.limits.passed_by(
            owner_id, stuck.media_type, stuck.tmdb_id, size, replaces=stuck
        )
        if passed is not None:
            raise OtherCopyTooLargeError
    download = pick_request(found, media_type=stuck.media_type, tmdb_id=stuck.tmdb_id)
    return OtherCopy(download, size, is_cam)


async def take_its_place(
    ctx: AppContext, stuck: PipelineJob, copy: OtherCopy, *, is_users_try: bool = False
) -> PipelineJob:
    """``stuck`` as it is now; one that recovered is left alone, and refused."""
    return await redo_job(
        ctx.store.get_job_by_id(stuck.id),
        copy.download,
        store=ctx.store,
        watchlist=ctx.watchlist,
        torrent=ctx.torrent,
        jellyfin=ctx.jellyfin,
        size_bytes=copy.size_bytes,
        is_users_try=is_users_try,
        is_capture=copy.is_capture,
        only_stuck=True,
        is_picked=True,
    )

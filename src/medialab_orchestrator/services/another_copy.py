"""Another copy for a download that is stuck: the best one that did not fail before."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from medialab_contracts import BestDownloadRequest, MediaType, ReleaseQuality

from medialab_orchestrator.core.deps import AppContext
from medialab_orchestrator.services.attention import never_started
from medialab_orchestrator.services.best_download import CopySearch, preferred_resolution
from medialab_orchestrator.services.download import pick_request, pick_size
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.metadata import resolve_title_year
from medialab_orchestrator.services.redo import redo_job
from medialab_orchestrator.store import JobStatus, PipelineJob

# The downloader takes no more.
_FAILED_MAX = 50


class NoOtherCopyError(Exception):
    def __init__(self) -> None:
        super().__init__("No other good copy can be found right now.")


class OtherCopyTooLargeError(Exception):
    def __init__(self) -> None:
        super().__init__("The only other copy is larger than you may add.")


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
    return _marks(failed), _marks(job for job in failed if not never_started(job))


def _marks(jobs: Iterable[PipelineJob]) -> list[str]:
    marks = [m for job in jobs for m in (job.torrent_hash or job.deleted_hash, job.release_name)]
    return list(dict.fromkeys(mark for mark in marks if mark))[:_FAILED_MAX]


async def _best(
    search: CopySearch, quality: ReleaseQuality, excluded: Iterable[list[str]]
) -> dict[str, Any] | None:
    for exclude in excluded:
        for fallback in (False, True):
            found = await search.pick(fallback=fallback, quality=quality, exclude=exclude)
            if found is not None:
                return found
    return None


async def try_another_copy(
    ctx: AppContext, asker: Asker, stuck: PipelineJob, *, title: str
) -> PipelineJob:
    """Its replacement. A general user stays within their limits."""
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
    if asker.id is not None and ctx.limits.apply_to(asker.id):
        passed = await ctx.limits.passed_by(
            asker.id, stuck.media_type, stuck.tmdb_id, size, replaces=stuck
        )
        if passed is not None:
            raise OtherCopyTooLargeError
    return await redo_job(
        # It may have been dealt with, or have recovered, during the search.
        ctx.store.get_job_by_id(stuck.id),
        pick_request(found, media_type=stuck.media_type, tmdb_id=stuck.tmdb_id),
        store=ctx.store,
        watchlist=ctx.watchlist,
        torrent=ctx.torrent,
        jellyfin=ctx.jellyfin,
        size_bytes=size,
        is_users_try=not asker.is_admin,
        is_capture=is_cam,
        only_stuck=True,
    )

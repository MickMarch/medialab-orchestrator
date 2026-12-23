"""Movies that download automatically: when to search, for what, and what a
finished download means for the list. See ``docs/specs/auto-download.md``.

Before the cinema release there is nothing. In cinemas there are only
recordings, taken when the user asked for one until then. Once out at home the
home release is searched, and replaces the recording when it is in the library.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

from medialab_contracts import (
    MediaType,
    MovieAvailability,
    MovieFollowState,
    MovieQuality,
    MovieStage,
    ReleaseQuality,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.clients import TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.copies import LibraryCopies, is_cam_name
from medialab_orchestrator.services.download import create_submitted_job, pick_request, submit_job
from medialab_orchestrator.store import (
    JobNotFoundError,
    JobStatus,
    JobStore,
    PipelineJob,
    WatchlistStore,
)
from medialab_orchestrator.store.watchlist import MovieJobs

STOPPED_STATUSES = frozenset({JobStatus.NEEDS_ATTENTION, JobStatus.DELETED, JobStatus.DISMISSED})
"""A FAILED job is not one: the health poll still retries it."""


def is_out_at_home(availability: MovieAvailability, today: date, fallback_days: int) -> bool:
    """TMDB lists no home release for many older films, so those count as out
    some time after the cinema."""
    if availability.home_date is not None:
        return availability.home_date <= today
    cinema = availability.cinema_date
    return cinema is not None and cinema + timedelta(days=fallback_days) <= today


def wanted_quality(
    availability: MovieAvailability,
    quality: MovieQuality,
    *,
    has_cam: bool,
    today: date,
    fallback_days: int,
) -> ReleaseQuality | None:
    """What to search for today, or ``None`` to wait."""
    if is_out_at_home(availability, today, fallback_days):
        return ReleaseQuality.HOME
    in_cinemas = availability.cinema_date is not None and availability.cinema_date <= today
    if quality is MovieQuality.CAM_FIRST and in_cinemas and not has_cam:
        return ReleaseQuality.CAPTURE
    return None


def movie_query(title: str, year: str | int | None) -> str:
    """Release names of movies carry the year."""
    return f"{title} {year or ''}".strip()


def movie_stage(movie: MovieFollowState, jobs: MovieJobs, store: JobStore) -> MovieStage:
    current, cam = _job(store, jobs.job_id), _job(store, jobs.cam_job_id)
    has_cam = cam is not None and cam.status is JobStatus.DONE
    if jobs.job_id is not None:
        if current is None or current.status in STOPPED_STATUSES:
            return MovieStage.STOPPED
        if current.status is not JobStatus.DONE:
            return MovieStage.REPLACING if has_cam else MovieStage.DOWNLOADING
    elif jobs.cam_job_id is not None and not has_cam:
        return MovieStage.STOPPED
    wanted = wanted_quality(
        movie.availability,
        movie.quality,
        has_cam=has_cam,
        today=datetime.now(UTC).date(),
        fallback_days=int(config.movie_home_fallback_days),
    )
    if wanted is not None:
        return MovieStage.SEARCHING
    return MovieStage.HAS_CAM if has_cam else MovieStage.WAITING


def with_stage(item: WatchlistItem, watchlist: WatchlistStore, store: JobStore) -> WatchlistItem:
    if item.movie is None:
        return item
    stage = movie_stage(item.movie, watchlist.movie_jobs(item.tmdb_id), store)
    return item.model_copy(update={"movie": item.movie.model_copy(update={"stage": stage})})


def _job(store: JobStore, job_id: str | None) -> PipelineJob | None:
    if job_id is None:
        return None
    try:
        return store.get_job_by_id(job_id)
    except JobNotFoundError:
        return None


def note_submitted(
    watchlist: WatchlistStore, job: PipelineJob, *, is_capture: bool = False
) -> None:
    """A download of a listed movie, by hand or by itself, is the one that counts."""
    if job.media_type is not MediaType.MOVIE:
        return
    before = watchlist.movie_jobs(job.tmdb_id)
    # The same id twice is a recording that has not arrived.
    cam = before.cam_job_id if before.cam_job_id != before.job_id else None
    watchlist.set_movie_jobs(job.tmdb_id, MovieJobs(job.id, job.id if is_capture else cam))


def note_finished(watchlist: WatchlistStore, job: PipelineJob) -> None:
    """A listed movie leaves the list once it is in the library, but a
    recording only stands in until the home release."""
    if job.media_type is not MediaType.MOVIE or not job.tmdb_id:
        return
    item = watchlist.get(MediaType.MOVIE, job.tmdb_id)
    if item is None:
        return
    is_capture = watchlist.movie_jobs(job.tmdb_id).cam_job_id == job.id
    if is_capture or is_cam_name(job.release_name):
        watchlist.set_movie_jobs(job.tmdb_id, MovieJobs(None, job.id))
    else:
        watchlist.remove(MediaType.MOVIE, job.tmdb_id)


def retry(watchlist: WatchlistStore, store: JobStore, tmdb_id: int) -> WatchlistItem:
    """Forget the download that stopped, but not the recording that is there."""
    cam = _job(store, watchlist.movie_jobs(tmdb_id).cam_job_id)
    keep = cam.id if cam is not None and cam.status is JobStatus.DONE else None
    return watchlist.retry_movie(tmdb_id, cam_job_id=keep)


class MovieFollower:
    """Searches the unpaused movies on the list that are due."""

    def __init__(
        self,
        *,
        store: JobStore,
        watchlist: WatchlistStore,
        torrent_client: TorrentDownloaderClient,
        copies: LibraryCopies,
    ) -> None:
        self._store = store
        self._watchlist = watchlist
        self._torrent = torrent_client
        self._copies = copies
        self._one_at_a_time = asyncio.Lock()
        self._woken: asyncio.Event | None = None

    def wake(self) -> None:
        """Look at the movies that were just added, resumed or retried."""
        if self._woken is not None:
            self._woken.set()

    async def run(self) -> None:
        self._woken = woken = asyncio.Event()
        while True:
            await woken.wait()
            woken.clear()
            if float(config.follow_poll_interval_seconds) > 0:
                await self.tick()

    async def tick(self) -> None:
        """One pass over every movie that is due. Never raises."""
        for item in self._watchlist.list(MediaType.MOVIE, WatchlistKind.FOLLOWING):
            if item.movie is None or item.movie.paused or not self._is_due(item.movie):
                continue
            try:
                await self.check(item.tmdb_id)
            except Exception as exc:  # one bad movie must not stop the sweep
                detail = exc.detail if isinstance(exc, AppException) else exc
                app_logger.warning("Movie %d not checked: %s", item.tmdb_id, detail)

    @staticmethod
    def _is_due(movie: MovieFollowState) -> bool:
        if movie.last_checked_at is None:
            return True
        # Half a tick early: the check itself takes time, and would otherwise
        # slip to one tick later each round.
        early = timedelta(seconds=float(config.follow_poll_interval_seconds) / 2)
        wait = timedelta(hours=float(config.movie_check_interval_hours)) - early
        return movie.last_checked_at + wait <= datetime.now(UTC)

    async def check(self, tmdb_id: int) -> list[str]:
        """Search for one movie and return the names of what was submitted."""
        async with self._one_at_a_time:
            item = self._watchlist.get(MediaType.MOVIE, tmdb_id)
            if item is None or item.movie is None:
                return []
            if self._is_taken(item):
                return []
            return await self._search(item, item.movie)

    def _is_taken(self, item: WatchlistItem) -> bool:
        """Whether there is nothing to search: a download is under way, was
        stopped, or brought the movie in."""
        jobs = self._watchlist.movie_jobs(item.tmdb_id)
        current = _job(self._store, jobs.job_id)
        if current is not None and current.status is JobStatus.DONE:
            # The service stopped between the two writes of a finished download.
            note_finished(self._watchlist, current)
            jobs = self._watchlist.movie_jobs(item.tmdb_id)
            if jobs.cam_job_id is None:
                return True
        if jobs.job_id is not None:
            return True
        cam = _job(self._store, jobs.cam_job_id)
        if jobs.cam_job_id is not None and (cam is None or cam.status is not JobStatus.DONE):
            return True
        for job in self._store.list_jobs_for_title(MediaType.MOVIE, item.tmdb_id):
            if job.status not in STOPPED_STATUSES | {JobStatus.DONE}:
                note_submitted(self._watchlist, job)
                return True
        return False

    async def _search(self, item: WatchlistItem, movie: MovieFollowState) -> list[str]:
        now = datetime.now(UTC)
        availability = await self._availability(item.tmdb_id)
        copies = await self._copies.of_movie(item.tmdb_id)
        if any(not copy.is_cam for copy in copies):
            app_logger.info("%s is in the library; off the list.", item.title)
            self._watchlist.remove(MediaType.MOVIE, item.tmdb_id)
            return []
        wanted = wanted_quality(
            availability,
            movie.quality,
            has_cam=bool(copies),
            today=now.date(),
            fallback_days=int(config.movie_home_fallback_days),
        )
        found = await self._pick(item, movie, wanted) if wanted is not None else None
        if not self._is_unchanged(item.tmdb_id, movie):
            return []  # not marked as checked, so the new options get their turn
        self._watchlist.mark_movie_checked(item.tmdb_id, now, availability)
        if found is None:
            return []
        request = pick_request(found, media_type=MediaType.MOVIE, tmdb_id=item.tmdb_id)
        job = create_submitted_job(
            self._store, request, replaces=[copy.file.path for copy in copies]
        )
        # Before it is sent: a refused download stops here until the user retries.
        note_submitted(self._watchlist, job, is_capture=wanted is ReleaseQuality.CAPTURE)
        job = await submit_job(
            job, request, store=self._store, torrent=self._torrent, refuse_known=True
        )
        app_logger.info("Auto-download: %s submitted as job %s", item.title, job.id)
        return [job.release_name]

    def _is_unchanged(self, tmdb_id: int, before: MovieFollowState) -> bool:
        """A search takes a while: the user may have stopped, paused, changed or
        downloaded it meanwhile."""
        item = self._watchlist.get(MediaType.MOVIE, tmdb_id)
        if item is None or item.movie is None or self._is_taken(item):
            return False
        now = item.movie
        return (now.paused, now.quality, now.resolution) == (
            before.paused,
            before.quality,
            before.resolution,
        )

    async def _availability(self, tmdb_id: int) -> MovieAvailability:
        try:
            return await self._torrent.movie_availability(tmdb_id)
        except AppException as exc:
            if exc.code is ErrorCode.TMDB_NOT_FOUND:
                return MovieAvailability()
            raise

    async def _pick(
        self, item: WatchlistItem, movie: MovieFollowState, wanted: ReleaseQuality
    ) -> dict[str, Any] | None:
        return await self._torrent.pick_torrent(
            movie_query(item.title, item.year),
            media_type=MediaType.MOVIE,
            resolution=movie.resolution,
            min_seeders=int(config.follow_minimum_seeders),
            quality=wanted,
            title=item.title,
            year=int(item.year) if item.year and item.year.isdecimal() else None,
            # A recording is a stand-in: any resolution will do.
            fallback=True if wanted is ReleaseQuality.CAPTURE else None,
        )

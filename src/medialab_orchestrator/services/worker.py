"""The pipeline worker: advances a job through its post-download lifecycle.

Driven by the completion webhook. Each step is idempotent and the job is
persisted after every transition, so a crash mid-pipeline resumes from the last
committed state on retry. Failure is forward-retry: the step records
``last_error`` and sets status FAILED; ``retry`` re-enters from the last good
state (the worker reads current status and runs the remaining steps).

Title/year come from TMDB (via torrent-downloader); PTN parses season and
episode per file. Moves go through the shared media mount, never a host shell.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from fastapi import status as fastapi_status
from medialab_contracts import MEDIA_TYPE_SUBDIRS, MediaType

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.attention import may_be_wrong_message, step_error_message
from medialab_orchestrator.services.copies import LibraryCopies
from medialab_orchestrator.services.deletion import SETTLED_STATUSES, names_of_other_downloads
from medialab_orchestrator.services.library_folder import existing_folder
from medialab_orchestrator.services.media_facts import read_facts
from medialab_orchestrator.services.metadata import (
    ORPHAN_TMDB_ID,
    parse_release_title_year,
    resolve_title_year,
)
from medialab_orchestrator.services.movies import note_finished
from medialab_orchestrator.services.notify import Arrival
from medialab_orchestrator.services.numbering import fetch_numbering, numbering_group
from medialab_orchestrator.services.rename import (
    EXTRAS_DIR,
    VIDEO_EXTENSIONS,
    RenameIncompleteError,
    RenamePlan,
    apply_plan,
    dump_plan,
    folder_around,
    free_beside,
    is_started,
    is_unplaceable,
    list_files,
    load_plan,
    placed_episodes,
    plan_rename,
    roots_in_use,
    source_root_name,
    staging_root,
    usable_root_name,
    video_count,
)
from medialab_orchestrator.services.right_show import CheckedFile, listed_minutes, why_wrong
from medialab_orchestrator.store import (
    JobStatus,
    JobStore,
    PipelineJob,
    Verdict,
    WatchlistStore,
)
from medialab_orchestrator.store.notices import NoticeStore

NO_VIDEO = "No video file in {name!r}. It may be fake or packed; it was left where it is, unopened."
UNPLACEABLE = "Video type not supported, so nothing was moved: {names}"
_REENTRY_STATUSES = frozenset(
    {
        JobStatus.DOWNLOAD_SUBMITTED,
        JobStatus.DOWNLOADING,
        JobStatus.FAILED,
        JobStatus.NEEDS_ATTENTION,
    }
)
_UNRETRYABLE = frozenset({JobStatus.DELETED})


class PipelineWorker:
    """Runs the post-download pipeline for a single job at a time.

    The webhook hands a hash to ``process``; the worker advances that job
    through the remaining steps. Steps are async (downstream HTTP) except the
    file move, which runs in a thread executor so the event loop is not blocked.
    """

    def __init__(
        self,
        *,
        store: JobStore,
        watchlist: WatchlistStore,
        torrent_client: TorrentDownloaderClient,
        jellyfin_client: JellyfinClient,
        notices: NoticeStore,
    ) -> None:
        self._store = store
        self._notices = notices
        self._watchlist = watchlist
        self._torrent = torrent_client
        self._jellyfin = jellyfin_client
        self._copies = LibraryCopies(
            store=store,
            watchlist=watchlist,
            torrent_client=torrent_client,
            jellyfin_client=jellyfin_client,
        )
        self._active: set[str] = set()

    async def process(self, torrent_hash: str) -> PipelineJob:
        """Advance the job from its current state to DONE, or FAILED on error."""
        job = self._store.get_job_by_hash(torrent_hash)
        if job.status in _UNRETRYABLE:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail=f"Job {job.id} was deleted; nothing to run.",
            )
        if job.id in self._active:
            # A second webhook or retry; the first run carries on.
            return job
        self._active.add(job.id)
        try:
            return await self._advance(job)
        finally:
            self._active.discard(job.id)

    async def _advance(self, job: PipelineJob) -> PipelineJob:
        # A freshly-arrived webhook job may still be DOWNLOAD_SUBMITTED /
        # DOWNLOADING; the first pipeline step is STOP_SEEDING.
        if job.status in _REENTRY_STATUSES:
            job = self._reenter(job)

        try:
            while job.status in _STEPS:
                job = await self._run_step(job)
        except Exception as exc:
            # Forward-retry saga: any step failure (a mapped AppException or an
            # unexpected error) marks the job FAILED with the step recorded, so
            # the background task never crashes silently and retry can resume.
            if self._store.get_job_by_id(job.id).status is JobStatus.DELETED:
                return self._store.get_job_by_id(job.id)
            detail = exc.detail if isinstance(exc, AppException) else str(exc)
            app_logger.warning(
                "Job %s failed at %s: %s", job.torrent_hash, job.status.value, detail
            )
            return self._store.update_job(
                job.id,
                status=JobStatus.FAILED,
                last_error=step_error_message(job.status, detail),
                attempts=job.attempts + 1,
            )
        return job

    def _reenter(self, job: PipelineJob) -> PipelineJob:
        """Set a not-yet-started or failed job to the first pipeline step.

        A FAILED job keeps the step it failed at recorded only in last_error;
        retry restarts the pipeline from STOP_SEEDING (every step is idempotent,
        so re-running the early steps is safe).
        """
        # It is complete, so somebody shared it after all.
        verdict = None if job.verdict is Verdict.DEAD else job.verdict
        return self._store.update_job(job.id, status=JobStatus.STOP_SEEDING, verdict=verdict)

    async def _run_step(self, job: PipelineJob) -> PipelineJob:
        step = _STEPS[job.status]
        return await step(self, job)

    async def _step_stop_seeding(self, job: PipelineJob) -> PipelineJob:
        # Remove the torrent from qBittorrent (files kept): once the pipeline owns
        # the files nothing should keep a handle on the download folder, which
        # RENAME is about to empty. Already-removed (404) counts as done.
        if job.torrent_hash is None:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail="Job reached STOP_SEEDING without a torrent hash.",
            )
        # Last chance to learn the on-disk root name before the torrent is gone.
        fields: dict[str, object] = {
            "status": JobStatus.RESOLVE_META,
            "seeding_removed_at": _utc_now(),
        }
        if job.source_path is None:
            content_path = await self._content_path_of(job.torrent_hash)
            if content_path:
                fields["source_path"] = source_root_name(content_path)
        await self._torrent.remove_transfer(job.torrent_hash)
        current = self._store.get_job_by_id(job.id)
        if current.status is not job.status:
            return current  # deleted meanwhile
        return self._store.update_job(job.id, **fields)

    async def _content_path_of(self, torrent_hash: str) -> str | None:
        payload = await self._torrent.transfers()
        for transfer in (payload or {}).get("data", []):
            if str(transfer.get("hash", "")).lower() == torrent_hash.lower():
                return str(transfer.get("content_path") or "") or None
        return None

    async def _step_resolve_meta(self, job: PipelineJob) -> PipelineJob:
        # The pipeline only runs once the completion webhook (which carries the
        # hash) has matched or stamped the job, so the hash is present here.
        if job.torrent_hash is None:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail="Job reached RESOLVE_META without a torrent hash.",
            )
        # The job already carries media_type and tmdb_id; nothing else is needed
        # from the downloader here. An orphan has no TMDB identity: its release
        # name is the only source of a title.
        if job.tmdb_id == ORPHAN_TMDB_ID:
            title, year = parse_release_title_year(job.release_name)
        else:
            title, year = await resolve_title_year(self._torrent, job.media_type, job.tmdb_id)
            current = self._store.get_job_by_id(job.id)
            if current.status is not job.status:
                return current  # deleted meanwhile
        return self._store.update_job(
            job.id,
            status=JobStatus.RENAME,
            resolved_title=title,
            resolved_year=year,
        )

    async def _step_rename(self, job: PipelineJob) -> PipelineJob:
        # Before the lock: reading a whole series can take minutes.
        why = await self._why_wrong(job)
        if why is not None and self._store.get_job_by_id(job.id).status is JobStatus.RENAME:
            app_logger.warning("Job %s held: %s", job.id, why)
            return self._store.update_job(
                job.id, status=JobStatus.NEEDS_ATTENTION, last_error=may_be_wrong_message(why)
            )
        # One at a time: two jobs planning together would choose the same name,
        # and a delete must not work from half of this.
        async with self._store.files_lock:
            job = self._store.get_job_by_id(job.id)
            if job.status is not JobStatus.RENAME:
                return job
            recorded = [Path(p) for p in job.placed_paths]
            stored = load_plan(job.rename_plan) if job.rename_plan else None
            if stored is None and recorded and all(p.exists() for p in recorded):
                # Placed before plans were stored; only the steps after it failed.
                return self._store.update_job(job.id, status=JobStatus.SCAN)
            plan = stored
            if plan is None or not is_started(plan, job.id, recorded):
                plan = await self._plan_rename(job)
                if stored is not None and video_count(plan) < video_count(stored):
                    # A video went missing since; applying what was stored says which.
                    plan = stored
                await asyncio.to_thread(self._name_files_of_older_jobs, job, plan.scan_dir)
                self._store.update_job(job.id, rename_plan=dump_plan(plan))
            placed = await self._apply(job, plan)
        return self._store.update_job(
            job.id,
            status=JobStatus.SCAN,
            dest_path=str(plan.scan_dir),
            placed_paths=[str(p) for p in placed],
        )

    async def _plan_rename(self, job: PipelineJob) -> RenamePlan:
        media_root = Path(config.media_mount_path) / MEDIA_TYPE_SUBDIRS[job.media_type]
        # The on-disk root recorded from qBittorrent's content path; the display
        # name is only a fallback for jobs that predate it.
        root_name = usable_root_name(job.source_path) or job.release_name
        staging = staging_root(media_root)
        source = staging / root_name
        files = await asyncio.to_thread(list_files, source)
        in_use = roots_in_use(await self._torrent.transfers(), job.media_type, but=job.torrent_hash)
        if not files:
            taken = in_use | names_of_other_downloads(self._store, job)
            around = await asyncio.to_thread(folder_around, root_name, staging, taken=taken)
            if around is not None:
                self._store.update_job(job.id, source_path=around)
                source = staging / around
                files = await asyncio.to_thread(list_files, source)
        if source.name in in_use:
            # Placing takes the whole folder, unfinished files of the other included.
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail=f"Another download still uses the folder {source.name}. Try again later.",
            )
        if not files:
            raise AppException(
                status_code=fastapi_status.HTTP_404_NOT_FOUND,
                code=ErrorCode.SOURCE_NOT_FOUND,
                detail=f"Download folder not found: {source}",
            )
        numbering = None
        if job.media_type is MediaType.SHOW and job.tmdb_id != ORPHAN_TMDB_ID:
            item = self._watchlist.get(MediaType.SHOW, job.tmdb_id)
            group = numbering_group(item.follow if item is not None else None)
            numbering = await fetch_numbering(self._torrent, job.tmdb_id, group)
            if numbering is None:
                # Placing without the map could file a release code in the wrong
                # season for good; fail now and let the retry place it.
                raise AppException(
                    status_code=fastapi_status.HTTP_502_BAD_GATEWAY,
                    code=ErrorCode.DOWNSTREAM_UNAVAILABLE,
                    detail="Show numbering unavailable; rename deferred.",
                )
        title, year = job.resolved_title or "", job.resolved_year or 0
        folder = await self._existing_folder(job, media_root, title, year)
        reserved = self._names_of_unfinished_jobs(job)
        plan = await asyncio.to_thread(
            partial(
                plan_rename,
                media_type=job.media_type,
                media_root=media_root,
                release_name=root_name,
                title=title,
                year=year,
                files=files,
                source=source,
                numbering=numbering,
                tmdb_id=job.tmdb_id if job.tmdb_id != ORPHAN_TMDB_ID else 0,
                folder=folder,
                is_free=free_beside(reserved),
            )
        )
        if not plan.moves:
            # Kept for a human: an archive, a disc image, or not a video at all.
            raise AppException(
                status_code=fastapi_status.HTTP_422_UNPROCESSABLE_CONTENT,
                code=ErrorCode.RENAME_INCOMPLETE,
                detail=NO_VIDEO.format(name=root_name),
            )
        unplaced = [f.path.name for f in files if is_unplaceable(f.path)]
        if unplaced:
            # Before anything moves: a sample placed alone would look like the movie.
            raise AppException(
                status_code=fastapi_status.HTTP_422_UNPROCESSABLE_CONTENT,
                code=ErrorCode.RENAME_INCOMPLETE,
                detail=UNPLACEABLE.format(names=", ".join(unplaced)),
            )
        if plan.extras:
            app_logger.warning(
                "Job %s: %d video(s) with no episode number placed under %s: %s",
                job.id,
                len(plan.extras),
                plan.scan_dir / EXTRAS_DIR,
                ", ".join(p.name for p in plan.extras),
            )
        return plan

    async def _why_wrong(self, job: PipelineJob) -> str | None:
        """What is wrong with a show release that medialab chose by itself. What a
        person chose, or said is right, is not questioned."""
        if (
            job.media_type is not MediaType.SHOW
            or job.tmdb_id == ORPHAN_TMDB_ID
            or job.picked_name is None
            or job.verdict is Verdict.RIGHT
            or job.rename_plan is not None  # it passed, and placing it began
        ):
            return None
        plan = await self._plan_rename(job)
        videos = {
            source: episodes
            for source, dest in plan.moves
            if source.suffix.lower() in VIDEO_EXTENSIONS
            and (episodes := placed_episodes([dest.name]))
        }
        if not videos:
            return None
        origin = await self._torrent.show_origin(job.tmdb_id)
        listed = (await self._torrent.series_episodes(job.tmdb_id)).episodes
        facts = await asyncio.to_thread(read_facts, list(videos))
        return why_wrong(
            [
                CheckedFile(facts.get(source), listed_minutes(listed, episodes))
                for source, episodes in videos.items()
            ],
            origin,
        )

    async def _apply(self, job: PipelineJob, plan: RenamePlan) -> list[Path]:
        recorded = list(job.placed_paths)

        def record(dest: Path) -> None:
            self._store.release_path(str(dest), job.id)
            if str(dest) not in recorded:
                recorded.append(str(dest))
                self._store.update_job(job.id, placed_paths=recorded)

        try:
            placed = await asyncio.to_thread(
                apply_plan,
                plan,
                tag=job.id,
                placed={Path(p) for p in job.placed_paths},
                record=record,
            )
        except RenameIncompleteError as exc:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.RENAME_INCOMPLETE,
                detail=str(exc),
            ) from exc
        if not placed:
            raise AppException(
                status_code=fastapi_status.HTTP_404_NOT_FOUND,
                code=ErrorCode.SOURCE_NOT_FOUND,
                detail=f"Download folder not found: {plan.source}",
            )
        return placed

    def _names_of_unfinished_jobs(self, job: PipelineJob) -> set[Path]:
        return {
            dest
            for other in self._store.list_jobs()
            if other.id != job.id and other.rename_plan and other.status not in SETTLED_STATUSES
            for _, dest in load_plan(other.rename_plan).moves
        }

    async def _existing_folder(
        self, job: PipelineJob, root: Path, title: str, year: int
    ) -> Path | None:
        try:
            titles = (await self._jellyfin.library_titles()).titles
        except AppException as exc:
            app_logger.warning("Job %s: library not listed: %s", job.id, exc.detail)
            titles = []
        return await asyncio.to_thread(
            existing_folder,
            titles,
            media_type=job.media_type,
            root=root,
            tmdb_id=job.tmdb_id if job.tmdb_id != ORPHAN_TMDB_ID else 0,
            title=title,
            year=year,
        )

    def _name_files_of_older_jobs(self, job: PipelineJob, folder: Path) -> None:
        """A movie job from before placed files were recorded owns its whole
        folder; with a second copy in there, deleting it would take both."""
        for other in self._store.list_jobs():
            if (
                other.id != job.id
                and other.status is JobStatus.DONE
                and other.media_type is MediaType.MOVIE
                and not other.files_known
                and other.dest_path == str(folder)
            ):
                found = [str(f.path) for f in list_files(folder)]
                gone: dict[str, object] = {} if found else {"dest_path": None}
                self._store.update_job(other.id, placed_paths=found, **gone)

    async def _step_scan(self, job: PipelineJob) -> PipelineJob:
        await self._jellyfin.scan(path=job.dest_path or "")
        job = self._store.get_job_by_id(job.id)
        if job.status is not JobStatus.SCAN:
            return job
        noted = self._note_copies(job)
        arrival = self._arrival(noted) if noted is not None else Arrival.PLAIN
        done = self._notices.finish_job(job.id, config.media_notice_detail, arrival)
        if noted is not None:
            # Otherwise the movie stays on the list, whose next check does both again.
            self._note_finished(done)
        await self._copies.replace_old(done)
        return self._store.get_job_by_id(done.id)

    def _note_copies(self, job: PipelineJob) -> PipelineJob | None:
        """Before the movie leaves the list, which knows its recording. ``None``
        when that failed, which never stops the job from finishing."""
        try:
            return self._copies.note_finished(job)
        except Exception as exc:
            app_logger.warning("Job %s: its copies were not noted: %s", job.id, exc)
            return None

    def _arrival(self, job: PipelineJob) -> Arrival:
        """An error only costs the wording."""
        try:
            return self._copies.arrival(job)
        except Exception as exc:
            app_logger.warning("Job %s: plain message, copies not read: %s", job.id, exc)
            return Arrival.PLAIN

    def _note_finished(self, job: PipelineJob) -> None:
        """A watchlist error never undoes a completed job."""
        try:
            note_finished(self._watchlist, job)
        except Exception as exc:
            app_logger.warning(
                "Job %s done, watchlist cleanup for %s %d failed: %s",
                job.id,
                job.media_type.value,
                job.tmdb_id,
                exc,
            )


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


_STEPS = {
    JobStatus.STOP_SEEDING: PipelineWorker._step_stop_seeding,
    JobStatus.RESOLVE_META: PipelineWorker._step_resolve_meta,
    JobStatus.RENAME: PipelineWorker._step_rename,
    JobStatus.SCAN: PipelineWorker._step_scan,
}

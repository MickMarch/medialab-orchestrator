"""Undo a download: plan what a delete would touch, then execute it.

A job may be mid-download (torrent and partial files), mid-pipeline (download
folder still in place), or placed (files in the library). The plan is computed
without side effects so the user sees the exact paths before confirming; the
execution runs the same plan, each step idempotent, and marks the job DELETED.
Nothing outside the media root is ever removed.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from fastapi import status as fastapi_status
from medialab_contracts import MEDIA_TYPE_SUBDIRS, MediaType

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.clients.jellyfin import SCAN_UPDATE_DELETED
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.media_files import (
    companions,
    folders_down_to,
    holds_only,
    is_video,
    leads_outside,
    listing,
    within_any,
)
from medialab_orchestrator.services.rename import (
    load_plan,
    roots_in_use,
    staging_root,
    unfinished_copies,
    usable_root_name,
)
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob

_TORRENT_MAY_REMAIN = frozenset({JobStatus.DOWNLOAD_SUBMITTED, JobStatus.DOWNLOADING})
SETTLED_STATUSES = frozenset({JobStatus.DONE, JobStatus.DELETED, JobStatus.DISMISSED})
PLACED_STATUSES = frozenset({JobStatus.SCAN, JobStatus.DONE})


@dataclass(frozen=True)
class DeletionPlan:
    torrent: bool
    download_folder: str | None
    placed_paths: list[str] = field(default_factory=list)
    scan_path: str | None = None
    refused: str | None = None


def _media_root(media_type: MediaType) -> Path:
    return Path(config.media_mount_path) / MEDIA_TYPE_SUBDIRS[media_type]


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def plan_deletion(job: PipelineJob) -> DeletionPlan:
    """What deleting this job would remove. Pure: touches no disk, no service."""
    if job.status is JobStatus.DELETED:
        return DeletionPlan(torrent=False, download_folder=None, refused="already deleted")
    root = _media_root(job.media_type)
    torrent = job.torrent_hash is not None and (
        job.status in _TORRENT_MAY_REMAIN or job.seeding_removed_at is None
    )
    root_name = usable_root_name(job.source_path) or usable_root_name(job.release_name)
    # Placing a stored plan ends with the download folder gone; one of that name
    # now is another job's.
    cleared = job.status is JobStatus.DONE and job.rename_plan is not None
    download_folder = str(staging_root(root) / root_name) if root_name and not cleared else None

    placed: list[str] = list(job.placed_paths)
    scan_path: str | None = None
    refused: str | None = None
    if job.status in PLACED_STATUSES and not placed and not job.files_known:
        if job.media_type is MediaType.MOVIE and job.dest_path:
            placed = [job.dest_path]
        else:
            refused = (
                "this job predates placed-file tracking; remove its episodes by hand under "
                f"{job.dest_path or root}"
            )
    if placed:
        # Movies: the folder itself goes, so tell Jellyfin about the library
        # root. Shows: the series folder stays (other seasons), so scan it.
        scan_path = job.dest_path if job.media_type is MediaType.SHOW else str(root)
    return DeletionPlan(
        torrent=torrent,
        download_folder=download_folder,
        placed_paths=placed,
        scan_path=scan_path,
        refused=refused,
    )


def remove_path(path: Path, root: Path) -> None:
    if not _within(path, root) or path.resolve() == root.resolve():
        raise AppException(
            status_code=fastapi_status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=ErrorCode.PERMISSION_DENIED,
            detail=f"Refusing to delete outside the media root: {path}",
        )
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _placed_targets(placed: list[str], root: Path) -> list[Path]:
    """What goes with these files: the outermost folder that holds nothing else
    of use, or each video with its own subtitles, pictures and metadata."""
    paths = [Path(path) for path in placed]
    videos = [path for path in paths if path.is_file() and is_video(path) and root in path.parents]
    own = {
        video: [c for c in companions(video, set(videos)) if not leads_outside(c, root)]
        for video in videos
    }
    going = {*paths, *(entry for entries in own.values() for entry in entries)}
    targets: list[Path] = []
    for video in videos:
        if within_any(video, targets):
            continue
        folder = next(
            (
                folder
                for folder in folders_down_to(video, root)
                if not leads_outside(folder, root) and holds_only(folder, going)
            ),
            None,
        )
        targets += [folder] if folder else [video, *own[video]]
    return [*targets, *(path for path in paths if not within_any(path, targets))]


def _delete_targets(targets: list[Path], root: Path) -> None:
    """One by one, each video before what belongs to it: when one is in use, a
    later try still finds the rest."""
    link = next((target for target in targets if target.is_symlink()), None)
    if link is not None:
        raise _cannot_delete(link, "it is a link to something else.")
    for target in targets:
        inside = target.rglob("*") if target.is_dir() else ()
        videos = [f for f in inside if is_video(f) and f.is_file() and not f.is_symlink()]
        for path in [*videos, target]:
            try:
                remove_path(path, root)
            except OSError as error:
                raise _cannot_delete(path, "it may be playing. Try again later.") from error
        prune_empty_parents(target, root)


def _cannot_delete(path: Path, why: str) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT,
        code=ErrorCode.PERMISSION_DENIED,
        detail=f"Could not delete {path.name}; {why}",
    )


def with_every_file(plan: DeletionPlan, media_type: MediaType) -> DeletionPlan:
    """The plan as the user should see it. Reads the disk."""
    root = _media_root(media_type)
    present = [t for t in _placed_targets(plan.placed_paths, root) if t.exists()]
    if not present:
        return plan
    names, _ = listing(present, root)
    return replace(plan, placed_paths=[str(root / name) for name in names])


def prune_empty_parents(path: Path, root: Path) -> None:
    parent = path.parent
    while _within(parent, root) and parent.resolve() != root.resolve():
        if parent.exists() and any(parent.iterdir()):
            return
        if parent.exists():
            parent.rmdir()
        parent = parent.parent


UNKNOWN_JOB_REFUSAL = "no such job"


def names_of_other_downloads(store: JobStore, job: PipelineJob) -> set[str]:
    """What the unsettled jobs of the same library call their downloads."""
    return {
        name
        for other in store.list_jobs()
        if other.id != job.id
        and other.media_type is job.media_type
        and other.status not in SETTLED_STATUSES
        for name in (other.source_path, other.release_name)
        if name
    }


def refused_plan(reason: str) -> DeletionPlan:
    """A plan that removes nothing, for an id that cannot be acted on."""
    return DeletionPlan(torrent=False, download_folder=None, refused=reason)


class DeletionService:
    def __init__(
        self,
        *,
        store: JobStore,
        torrent_client: TorrentDownloaderClient,
        jellyfin_client: JellyfinClient,
    ) -> None:
        self._store = store
        self._torrent = torrent_client
        self._jellyfin = jellyfin_client

    async def execute(
        self, job: PipelineJob, *, only_if: Callable[[PipelineJob], bool] | None = None
    ) -> PipelineJob:
        """``only_if`` is asked once nothing else moves files anymore: the job can
        have finished while this waited. When it says no, nothing is deleted."""
        async with self._store.files_lock:
            now = self._store.get_job_by_id(job.id)
            if only_if is not None and not only_if(now):
                return now
            return await self._execute(now)

    async def _used_by_another(self, job: PipelineJob, root_name: str) -> bool:
        if root_name in names_of_other_downloads(self._store, job):
            return True
        try:
            transfers = await self._torrent.transfers()
        except AppException as exc:
            app_logger.warning("Job %s: download folder kept: %s", job.id, exc.detail)
            return True
        return root_name in roots_in_use(transfers, job.media_type, but=job.torrent_hash)

    async def _execute(self, job: PipelineJob) -> PipelineJob:
        plan = plan_deletion(job)
        if plan.refused:
            raise AppException(
                status_code=fastapi_status.HTTP_409_CONFLICT,
                code=ErrorCode.INVALID_INPUT,
                detail=plan.refused,
            )
        root = _media_root(job.media_type)
        if plan.torrent and job.torrent_hash:
            await self._torrent.remove_transfer(job.torrent_hash, delete_files=True)
        if plan.download_folder and not await self._used_by_another(
            job, Path(plan.download_folder).name
        ):
            await asyncio.to_thread(remove_path, Path(plan.download_folder), staging_root(root))
        copies: dict[str, Path] = {}
        if job.rename_plan:
            moves = load_plan(job.rename_plan)
            pairs = zip(moves.moves, unfinished_copies(moves, job.id), strict=True)
            copies = {str(dest): copy for (_, dest), copy in pairs if copy.exists()}
        # Recorded, but stopped short of its name; what has it now is not ours.
        mine = [placed for placed in plan.placed_paths if placed not in copies]
        # Before the copies go: without them a whole folder could go that was not shown.
        targets = await asyncio.to_thread(_placed_targets, mine, root)
        for copy in copies.values():
            await asyncio.to_thread(remove_path, copy, root)
            await asyncio.to_thread(prune_empty_parents, copy, root)
        try:
            await asyncio.to_thread(_delete_targets, targets, root)
        except Exception:
            # Some may be gone. Why the rest is not matters more than a failed scan.
            try:
                await self._scan_deleted(plan)
            except AppException as exc:
                app_logger.warning("Jellyfin was not told about a deletion: %s", exc.detail)
            raise
        await self._scan_deleted(plan)
        app_logger.info("Deleted job %s: %s", job.id, plan)
        return self._store.update_job(
            job.id,
            status=JobStatus.DELETED,
            last_error=None,
            deleted_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    async def _scan_deleted(self, plan: DeletionPlan) -> None:
        if plan.scan_path:
            await self._jellyfin.scan(path=plan.scan_path, update_type=SCAN_UPDATE_DELETED)

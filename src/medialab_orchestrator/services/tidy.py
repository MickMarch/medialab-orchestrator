"""Tidy names: rename titles that are already in the library, and undo it.

One title is moved at a time, first a single one and then a few per round. After
each round Jellyfin is told, and has to list every title of it under the same
TMDB id before the next round starts. What the users had watched is saved before
a title moves and put back once it is listed. If Jellyfin does not follow, the
run stops; it can be continued or undone.
"""

import asyncio
from collections.abc import Sequence
from pathlib import Path

from fastapi import status as fastapi_status
from medialab_contracts import (
    LibraryTitle,
    MediaType,
    PlayState,
    TidyPreview,
    TidyProgress,
    TidyRun,
    TidyRunRequest,
    TidyState,
)

from medialab_orchestrator.clients import JellyfinClient, TorrentDownloaderClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.deletion import SETTLED_STATUSES
from medialab_orchestrator.services.library import (
    HOST_FOLDER_UNKNOWN,
    SCAN_UPDATE_DELETED,
    local_path,
)
from medialab_orchestrator.services.rename import is_unfinished, load_plan
from medialab_orchestrator.services.tidy_moves import (
    Move,
    MoveError,
    apply_moves,
    moved,
    reverse,
)
from medialab_orchestrator.services.tidy_plan import (
    LibraryEntry,
    TidyPlan,
    plan_library,
    preview,
)
from medialab_orchestrator.store import JobStore
from medialab_orchestrator.store.jobs import PipelineJob
from medialab_orchestrator.store.tidy import (
    TidyItem,
    TidyRecord,
    TidyRow,
    TidyRunRow,
    TidyStore,
)

FIRST_ROUND = 1
ROUND = 10
CHECK_INTERVAL_SECONDS = 15.0
CHECK_LIMIT_SECONDS = 900.0
"""Jellyfin waits a minute after a change before it looks, and longer when busy."""

IN_TORRENT = "a torrent in qBittorrent still uses its files"
BEING_PLACED = "a download is being placed in it"
BEING_WATCHED = "someone is watching it"
CHANGED = "The library changed since the preview. Look at the new one first."
RUNNING = "Tidy names is already running."
UNFINISHED_RUN = "The last run stopped halfway a title. Continue or undo it first."
NOTHING_TO_UNDO = "There is nothing to undo."
NOTHING_LEFT = "There is nothing left to do."
NOT_LISTED = (
    "Jellyfin did not list {titles} under the new name in time. "
    "Look at it in Jellyfin, then continue or undo."
)
NOT_RESTORED = "Watched marks or positions of {count} could not be put back"
GONE = "No longer there: {names}"

_PENDING = {
    False: (TidyState.WAITING, TidyState.MOVING, TidyState.CHECKING),
    True: (TidyState.DONE, TidyState.MOVING, TidyState.CHECKING),
}
"""What is still to be done, renaming and undoing."""


def _refuse(detail: str) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT,
        code=ErrorCode.INVALID_INPUT,
        detail=detail,
    )


def host_path(path: Path) -> str:
    """A path as Jellyfin on the host knows it."""
    below = path.relative_to(config.media_mount_path).parts
    base = config.media_host_dir or ""
    separator = "\\" if "\\" in base or ":" in base else "/"
    return separator.join([base.rstrip("\\/"), *below])


def newest(states: Sequence[PlayState]) -> list[PlayState]:
    """One per user and episode: of two copies, the one watched last."""
    found: dict[tuple[str, int | None, int | None], PlayState] = {}
    for state in states:
        key = (state.user_id, state.season, state.episode)
        other = found.get(key)
        if other is None:
            found[key] = state
            continue
        first, last = sorted((other, state), key=_watched)
        found[key] = last.model_copy(update={"favorite": first.favorite or last.favorite})
    return list(found.values())


def _watched(state: PlayState) -> tuple[float, int, int]:
    at = state.last_played_at.timestamp() if state.last_played_at else 0
    return at, state.play_count, state.position_ticks


def _record(plan: TidyPlan) -> TidyRecord:
    assert plan.target is not None
    items = []
    for entry in plan.entries:
        found = (local_path(file.path, entry.title.media_type) for file in entry.files)
        videos = list(dict.fromkeys(str(path) for path in found if path is not None))
        items.append(TidyItem(item_id=entry.title.item_id, videos=videos))
    return TidyRecord(
        view=plan.view(),
        root=str(plan.root),
        target=str(plan.target),
        folders=[str(folder) for folder in plan.folders],
        moves=[(str(old), str(new)) for old, new in plan.moves],
        items=items,
    )


def _moves(record: TidyRecord, undoing: bool) -> list[Move]:
    moves = [(Path(old), Path(new)) for old, new in record.moves]
    return reverse(moves) if undoing else moves


class TidyService:
    def __init__(
        self,
        *,
        jobs: JobStore,
        store: TidyStore,
        torrent_client: TorrentDownloaderClient,
        jellyfin_client: JellyfinClient,
    ) -> None:
        self._jobs = jobs
        self._store = store
        self._torrent = torrent_client
        self._jellyfin = jellyfin_client
        self._task: asyncio.Task[None] | None = None
        self._starting = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def preview(self) -> TidyPreview:
        return preview(await self._plan())

    async def _library(self) -> list[LibraryEntry]:
        listed = (await self._jellyfin.library_files_of_all()).titles
        return [LibraryEntry(title=found.title, files=found.files) for found in listed]

    async def _plan(self) -> list[TidyPlan]:
        if not config.media_host_dir:
            raise _refuse(HOST_FOLDER_UNKNOWN)
        library = await self._library()
        in_torrents = await self._torrent_paths()
        plans = await asyncio.to_thread(plan_library, library)
        for plan in plans:
            if any(_touches(folder, in_torrents, plan.root) for folder in plan.folders) or any(
                old in in_torrents for old, _ in plan.moves
            ):
                plan.moves, plan.notes, plan.left_alone = [], [], IN_TORRENT
        return plans

    async def _torrent_paths(self) -> set[Path]:
        payload = await self._torrent.transfers()
        found = (transfer.get("content_path") for transfer in (payload or {}).get("data", []))
        return {Path(str(path)) for path in found if path}

    def last_run(self) -> TidyRun | None:
        run = self._store.last_run()
        if run is None:
            return None
        return TidyRun(
            **run.model_dump(),
            running=self.is_running,
            titles=[
                TidyProgress(title=row.record.view, state=row.state, detail=row.detail)
                for row in self._store.rows(run.id)
            ],
        )

    async def start(self, request: TidyRunRequest) -> TidyRun:
        async with self._starting:
            self._check_idle()
            last = self._store.last_run()
            halfway = (TidyState.MOVING, TidyState.CHECKING)
            if last and any(row.state in halfway for row in self._store.rows(last.id)):
                raise _refuse(UNFINISHED_RUN)
            wanted = set(request.fingerprints)
            plans = [p for p in await self._plan() if p.moves and p.view().fingerprint in wanted]
            if len(plans) != len(wanted):
                raise _refuse(CHANGED)
            self._store.create_run(await asyncio.to_thread(lambda: [_record(p) for p in plans]))
            return self._launch()

    async def resume(self) -> TidyRun:
        async with self._starting:
            self._check_idle()
            run = self._store.last_run()
            if run is None or not self._pending(run):
                raise _refuse(NOTHING_LEFT)
            return self._launch()

    async def undo(self) -> TidyRun:
        async with self._starting:
            self._check_idle()
            run = self._store.last_run()
            undoing = _PENDING[True]
            if run is None or not any(r.state in undoing for r in self._store.rows(run.id)):
                raise _refuse(NOTHING_TO_UNDO)
            self._store.set_undoing(run.id)
            return self._launch()

    def _check_idle(self) -> None:
        if self.is_running:
            raise _refuse(RUNNING)

    def _launch(self) -> TidyRun:
        run = self._store.last_run()
        assert run is not None
        self._store.set_stopped(run.id, "")
        self._task = asyncio.create_task(self._run(run))
        view = self.last_run()
        assert view is not None
        return view

    async def stop(self) -> None:
        """At shutdown. What was begun is written down and can be continued."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _pending(self, run: TidyRunRow) -> list[TidyRow]:
        return [row for row in self._store.rows(run.id) if row.state in _PENDING[run.undoing]]

    async def _run(self, run: TidyRunRow) -> None:
        try:
            size = FIRST_ROUND
            while pending := self._pending(run)[:size]:
                for row in pending:
                    await self._rename(row, run.undoing)
                await self._settle(run)
                size = ROUND
        except AppException as error:
            app_logger.warning("Tidy names stopped: %s", error.detail)
            self._store.set_stopped(run.id, error.detail)
        except Exception as error:
            app_logger.exception("Tidy names stopped")
            self._store.set_stopped(run.id, f"Something went wrong: {type(error).__name__}")

    # One title

    async def _rename(self, row: TidyRow, undoing: bool) -> None:
        async with self._jobs.files_lock:
            if row.state is not TidyState.CHECKING or undoing:
                reason = await asyncio.to_thread(self._busy, row.record)
                if reason is None and row.state is not TidyState.MOVING:
                    reason = await self._save_play_states(row, undoing)
                if reason is not None:
                    self._set_aside(row, undoing, reason)
                    return
            self._store.set_state(row.id, TidyState.MOVING)
            moves = _moves(row.record, undoing)
            work = asyncio.ensure_future(asyncio.to_thread(self._move, row, moves, undoing))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                # At shutdown the title it is in is still finished.
                await asyncio.gather(work, return_exceptions=True)
                raise
        await self._tell_jellyfin(row.record, undoing)

    def _set_aside(self, row: TidyRow, undoing: bool, reason: str) -> None:
        if undoing:
            raise _refuse(f"{row.record.view.title}: {reason}. Try again later.")
        self._store.set_state(row.id, TidyState.SKIPPED, reason)

    def _move(self, row: TidyRow, moves: list[Move], undoing: bool) -> None:
        try:
            gone = apply_moves(moves, Path(row.record.root))
        except MoveError as error:
            if undoing:
                self._store.set_state(row.id, TidyState.DONE, str(error))
                raise _refuse(f"{row.record.view.title}: {error}.") from error
            self._store.set_state(row.id, TidyState.SKIPPED, str(error))
            return
        self._update_jobs(row.record, moves, undoing)
        detail = GONE.format(names=", ".join(gone)) if gone else ""
        self._store.set_state(row.id, TidyState.CHECKING, detail)

    def _busy(self, record: TidyRecord) -> str | None:
        folders = [Path(folder) for folder in {*record.folders, record.target}]
        own = [folder for folder in folders if folder != Path(record.root)]
        promised = (
            dest
            for job in self._jobs.list_jobs()
            if job.rename_plan and job.status not in SETTLED_STATUSES
            for _, dest in load_plan(job.rename_plan).moves
        )
        if any(folder in dest.parents for dest in promised for folder in own):
            return BEING_PLACED
        if any(is_unfinished(path) for f in own if f.is_dir() for path in f.rglob("*")):
            return BEING_PLACED
        return None

    async def _save_play_states(self, row: TidyRow, undoing: bool) -> str | None:
        """Read again before undoing, so that what was watched since is kept."""
        items = row.record.items
        ids = {item.item_id: item.item_id for item in items}
        if undoing:
            listed = await asyncio.to_thread(_by_video, await self._library())
            for item in items:
                moves = _moves(row.record, undoing=False)
                now = [listed.get(_fold(moved(Path(v), moves))) for v in item.videos]
                title = next((t for t in now if t is not None), None)
                ids[item.item_id] = title.item_id if title else ""
        for item in items:
            if not ids[item.item_id]:
                continue
            found = await self._jellyfin.play_states(ids[item.item_id])
            if found.playing:
                return BEING_WATCHED
            item.play_states = newest([*item.play_states, *found.states])
        self._store.save_record(row.id, row.record)
        return None

    def _update_jobs(self, record: TidyRecord, moves: list[Move], undoing: bool) -> None:
        sources = [Path(folder) for folder in record.folders]
        target = Path(record.target)
        for job in self._jobs.list_jobs():
            if not undoing and len(sources) > 1:
                job = self._name_files(job, moves, sources, target)
            fields = _job_fields(job, moves, sources, target)
            if not fields:
                continue
            for path in job.placed_paths:
                new = str(moved(Path(path), moves))
                if new != path:
                    self._jobs.release_path(new, job.id)
            self._jobs.update_job(job.id, **fields)

    def _name_files(
        self, job: PipelineJob, moves: list[Move], sources: list[Path], target: Path
    ) -> PipelineJob:
        """A movie job from before placed files were recorded owns its whole
        folder; once copies are joined, deleting it would take the others."""
        if job.files_known or job.media_type is not MediaType.MOVIE or not job.dest_path:
            return job
        folder = Path(job.dest_path)
        if folder not in sources:
            return job
        own = [new for old, new in moves if folder in old.parents]
        if folder == target:
            brought = [new for old, new in moves if folder not in old.parents]
            entries = target.iterdir() if target.is_dir() else iter(())
            own = [entry for entry in entries if entry not in brought]
        return self._jobs.update_job(job.id, placed_paths=[str(path) for path in sorted(own)])

    async def _tell_jellyfin(self, record: TidyRecord, undoing: bool) -> None:
        """Jellyfin also watches the folders itself, so a failure here only costs time."""
        root = Path(record.root)
        old = [Path(f) for f in record.folders if Path(f) != root]
        old += [Path(video) for item in record.items for video in item.videos if not old]
        new = [Path(record.target)]
        gone, there = (new, old) if undoing else (old, new)
        try:
            for path in gone:
                if not path.exists():
                    await self._jellyfin.scan(path=host_path(path), update_type=SCAN_UPDATE_DELETED)
            for path in there:
                await self._jellyfin.scan(path=host_path(path))
        except AppException as error:
            app_logger.warning("Jellyfin was not told about a rename: %s", error.detail)

    # What Jellyfin makes of it

    async def _settle(self, run: TidyRunRow) -> None:
        waited = 0.0
        while rows := [r for r in self._store.rows(run.id) if r.state is TidyState.CHECKING]:
            listed = await asyncio.to_thread(_by_video, await self._library())
            for row in rows:
                found = await asyncio.to_thread(_found, row.record, listed, run.undoing)
                if found is not None:
                    await self._restore(row, found, run.undoing)
            if not any(r.state is TidyState.CHECKING for r in self._store.rows(run.id)):
                return
            if waited >= CHECK_LIMIT_SECONDS:
                names = ", ".join(
                    r.record.view.title
                    for r in self._store.rows(run.id)
                    if r.state is TidyState.CHECKING
                )
                raise _refuse(NOT_LISTED.format(titles=names))
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            waited += CHECK_INTERVAL_SECONDS

    async def _restore(self, row: TidyRow, found: dict[str, str], undoing: bool) -> None:
        """``found`` is the item each old one has become."""
        missing = 0
        for item_id in dict.fromkeys(found.values()):
            states = newest(
                [s for i in row.record.items if found[i.item_id] == item_id for s in i.play_states]
            )
            if states:
                missing += len((await self._jellyfin.restore_play_states(item_id, states)).missing)
        notes = [row.detail, NOT_RESTORED.format(count=missing) if missing else ""]
        state = TidyState.UNDONE if undoing else TidyState.DONE
        self._store.set_state(row.id, state, ". ".join(filter(None, notes)))


def _fold(path: Path) -> str:
    return str(path).casefold()


def _touches(folder: Path, paths: set[Path], root: Path) -> bool:
    if folder == root:
        return False
    return any(path == folder or folder in path.parents or path in folder.parents for path in paths)


def _by_video(library: list[LibraryEntry]) -> dict[str, LibraryTitle]:
    found = ((local_path(f.path, e.title.media_type), e.title) for e in library for f in e.files)
    return {_fold(path): title for path, title in found if path is not None}


def _found(
    record: TidyRecord, listed: dict[str, LibraryTitle], undoing: bool
) -> dict[str, str] | None:
    """The item every old one is now, or None while Jellyfin is not there yet."""
    moves = _moves(record, undoing=False)
    now: dict[str, str] = {}
    for item in record.items:
        paths = [Path(video) for video in item.videos]
        if not undoing:
            paths = [moved(path, moves) for path in paths]
        titles = [listed.get(_fold(path)) for path in paths if path.exists()]
        ids = {title.item_id for title in titles if title and title.tmdb_id == record.view.tmdb_id}
        if any(title is None for title in titles) or len(ids) != 1:
            return None
        now[item.item_id] = ids.pop()
    if not undoing and len(set(now.values())) != 1:
        return None
    return now


def _job_fields(
    job: PipelineJob, moves: list[Move], sources: list[Path], target: Path
) -> dict[str, object]:
    """What changes on a job when its files move, in either direction."""
    fields: dict[str, object] = {}
    placed = [str(moved(Path(path), moves)) for path in job.placed_paths]
    if placed != job.placed_paths:
        fields["placed_paths"] = placed
    if job.dest_path and Path(job.dest_path) in {*sources, target}:
        folders = [target, *sources]
        holding = [f for path in placed for f in folders if f in Path(path).parents]
        # Without a list of its files, a job has the one folder there is.
        there = [folder for folder in folders if folder.is_dir()]
        dest = str(next(iter([*holding, *there]), job.dest_path))
        if dest != job.dest_path:
            fields["dest_path"] = dest
    return fields

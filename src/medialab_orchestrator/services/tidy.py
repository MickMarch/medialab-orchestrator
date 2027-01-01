"""Tidy names: rename titles that are already in the library, and undo it.

One title is moved at a time, first a single one and then a few per round. After
each round Jellyfin is told, and has to list every title of it under the same
TMDB id before the next round starts. What the users had watched is saved before
a title moves and put back once it is listed. If Jellyfin does not follow, the
run stops; it can be continued or undone.

A title moves completely or not at all. If it can do neither, because a file is
in use both ways, the run stops there with the title still marked as moving, and
continuing or undoing goes on from the exact move it was at.
"""

import asyncio
import os
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from functools import partial
from pathlib import Path
from typing import TypeVar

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
from medialab_orchestrator.clients.jellyfin import SCAN_UPDATE_DELETED
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.deletion import SETTLED_STATUSES
from medialab_orchestrator.services.library import (
    HOST_FOLDER_UNKNOWN,
    local_path,
)
from medialab_orchestrator.services.rename import is_unfinished, load_plan
from medialab_orchestrator.services.tidy_moves import (
    Move,
    MoveError,
    go,
    moved,
    remove_empty_folders,
)
from medialab_orchestrator.services.tidy_plan import (
    LibraryEntry,
    TidyPlan,
    plan_library,
    preview,
)
from medialab_orchestrator.store import JobStore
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

ATTEMPTS = 3
"""For one call to another service, and for putting play states back."""

IN_TORRENT = "a torrent in qBittorrent still uses its files"
BEING_PLACED = "a download is being placed in it"
BEING_WATCHED = "someone is watching it"
CHANGED_SINCE = "its files changed since the preview"
NOT_LISTED_NOW = "Jellyfin does not list it right now"
CHANGED = "The library changed since the preview. Look at the new one first."
RUNNING = "Tidy names is already running."
UNFINISHED_RUN = "The last run stopped halfway a title. Continue or undo it first."
NOTHING_TO_UNDO = "There is nothing to undo."
NOTHING_LEFT = "There is nothing left to do."
NOT_LISTED = (
    "Jellyfin did not list {titles} under the right name in time. "
    "Look at it in Jellyfin, then continue or undo."
)
HALFWAY = "{title} is only partly moved: {reason}. Close what uses it, then continue or undo."
NOT_NOW = "{title}: {reason}. Try again later."
SOME_NOT_UNDONE = "Some titles could not get their old names back. The reasons are listed here."
NOT_RESTORED = "Watched marks or positions of {count} could not be put back"
SOME_NOT_RESTORED = (
    "Not every watched mark or position could be put back. The titles are listed here. "
    "Continue goes on with the rest."
)
NO_MEDIA = "The media folder is empty or missing. Is its drive connected?"
GONE = "No longer there: {names}"

_PENDING = {
    False: (TidyState.WAITING, TidyState.MOVING, TidyState.CHECKING),
    True: (TidyState.DONE, TidyState.MOVING, TidyState.CHECKING),
}
"""What is still to be done, renaming and undoing."""
_TRICKPLAY = ".trickplay"

T = TypeVar("T")


class _CannotMoveError(Exception):
    """This title stays as it is; the others go on."""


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
        before=_contents(folder for folder in plan.folders if folder != plan.root),
    )


def _contents(folders: Iterable[Path]) -> list[str]:
    """Every file, with a folder of preview pictures as one."""
    found = []
    for folder in folders:
        for base, below, files in os.walk(folder):
            found += [str(Path(base) / name) for name in files]
            found += [str(Path(base) / name) for name in below if name.endswith(_TRICKPLAY)]
            below[:] = [name for name in below if not name.endswith(_TRICKPLAY)]
    return sorted(found)


def _moves(record: TidyRecord) -> list[Move]:
    return [(Path(old), Path(new)) for old, new in record.moves]


def _after(path: Path, moves: Iterable[Move]) -> Path:
    for move in moves:
        path = moved(path, move)
    return path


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

    @property
    def is_halfway(self) -> bool:
        """Files are on the move, or a stopped run has left a title in between."""
        run = self.last_run()
        between = (TidyState.MOVING, TidyState.CHECKING)
        return self.is_running or (
            run is not None and any(title.state in between for title in run.titles)
        )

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
            if _in_torrent(in_torrents, plan.root, plan.folders, plan.moves):
                plan.moves, plan.notes, plan.left_alone = [], [], IN_TORRENT
        return plans

    async def _torrent_paths(self) -> set[str]:
        payload = await self._torrent.transfers()
        found = (transfer.get("content_path") for transfer in (payload or {}).get("data", []))
        return {_fold(Path(str(path))) for path in found if path}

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
            size, failed = FIRST_ROUND, set[int]()
            while pending := [r for r in self._pending(run) if r.id not in failed][:size]:
                for row in pending:
                    try:
                        await self._take(row, run.undoing)
                    except _CannotMoveError as reason:
                        failed.add(row.id)
                        # Undoing, it keeps its new name and can be tried again.
                        state = TidyState.DONE if run.undoing else TidyState.SKIPPED
                        self._store.set_state(row.id, state, str(reason))
                await self._settle(run)
                size = ROUND
            if run.undoing and failed:
                raise _refuse(SOME_NOT_UNDONE)
        except AppException as error:
            app_logger.warning("Tidy names stopped: %s", error.detail)
            self._store.set_stopped(run.id, error.detail)
        except Exception as error:
            app_logger.exception("Tidy names stopped")
            self._store.set_stopped(run.id, f"Something went wrong: {type(error).__name__}")

    async def _patiently(self, call: Callable[[], Awaitable[T]]) -> T:
        """Another service can be too busy to answer while Jellyfin scans."""
        for _ in range(ATTEMPTS - 1):
            try:
                return await call()
            except AppException as error:
                app_logger.info("Tidy names tries again: %s", error.detail)
                await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        return await call()

    # One title

    async def _take(self, row: TidyRow, undoing: bool) -> None:
        end = 0 if undoing else len(row.record.moves)
        if row.state is TidyState.CHECKING and row.done == end:
            # Everything is moved already. Only Jellyfin has yet to follow.
            await self._tell_jellyfin(row.record, undoing)
            return
        begun = row.state is TidyState.MOVING
        if not begun:
            await self._save_play_states(row, undoing)
        async with self._jobs.files_lock:
            in_torrents = await self._patiently(self._torrent_paths)
            reason = await asyncio.to_thread(self._why_not, row, undoing, in_torrents)
            if reason is not None:
                if begun or row.state is TidyState.CHECKING:
                    raise _refuse(NOT_NOW.format(title=row.record.view.title, reason=reason))
                raise _CannotMoveError(reason)
            work = asyncio.ensure_future(asyncio.to_thread(self._move, row, undoing))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                # At shutdown the title it is in is still finished.
                await asyncio.gather(work, return_exceptions=True)
                raise
        await self._tell_jellyfin(row.record, undoing)

    def _why_not(self, row: TidyRow, undoing: bool, in_torrents: set[str]) -> str | None:
        record = row.record
        root, target = Path(record.root), Path(record.target)
        _check_media(root)
        folders = [Path(folder) for folder in record.folders]
        moves = _moves(record)
        if _in_torrent(in_torrents, root, [*folders, target], [*moves, *(m[::-1] for m in moves)]):
            return IN_TORRENT
        own = [folder for folder in {*folders, target} if folder != root]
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
        if row.state is TidyState.WAITING:
            # What came since would be left behind, and split the title in two.
            now = _contents(folder for folder in folders if folder != root)
            if now != record.before or not all(old.exists() for old, _ in moves):
                return CHANGED_SINCE
        return None

    def _move(self, row: TidyRow, undoing: bool) -> None:
        record = row.record
        if undoing and row.state is not TidyState.MOVING:
            self._bring_along(row)
        if row.state is TidyState.WAITING:
            self._name_job_files(record)
        was = row.state
        self._store.set_state(row.id, TidyState.MOVING)
        start, end = (len(record.moves), 0) if undoing else (0, len(record.moves))
        try:
            gone = self._go(row, end)
        except MoveError as error:
            try:
                self._go(row, start)
            except MoveError as stuck:
                reason = HALFWAY.format(title=record.view.title, reason=stuck)
                raise _refuse(reason) from stuck
            if undoing and was is not TidyState.DONE:
                # Jellyfin never listed it, so it is not done.
                self._store.set_state(row.id, TidyState.CHECKING)
                raise _refuse(NOT_NOW.format(title=record.view.title, reason=error)) from error
            raise _CannotMoveError(str(error)) from error
        if not undoing:
            record.after = _contents([Path(record.target)])
            self._store.save(row)
        detail = GONE.format(names=", ".join(gone)) if gone else ""
        self._store.set_state(row.id, TidyState.CHECKING, detail)

    def _go(self, row: TidyRow, end: int) -> list[str]:
        """Make the moves up to ``end``, with the jobs that own the files."""
        record = row.record
        root = Path(record.root)
        jobs = {job.id: job for job in self._jobs.list_jobs() if job.placed_paths}

        def on_move(move: Move, done: int) -> None:
            for job in list(jobs.values()):
                placed = [str(moved(Path(path), move)) for path in job.placed_paths]
                if placed == job.placed_paths:
                    continue
                for path in set(placed) - set(job.placed_paths):
                    self._jobs.release_path(path, job.id)
                jobs[job.id] = self._jobs.update_job(job.id, placed_paths=placed)
            row.done = done
            self._store.set_done(row.id, done)

        try:
            return go(_moves(record), row.done, end, on_move)
        finally:
            remove_empty_folders((path for move in _moves(record) for path in move), root)
            self._point_jobs(record)

    def _bring_along(self, row: TidyRow) -> None:
        """What was added to the new folder since goes back with the title."""
        record = row.record
        if row.done != len(record.moves) or not record.after:
            return
        known = set(record.after)
        moves = _moves(record)
        for name in _contents([Path(record.target)]):
            path = Path(name)
            old = None if name in known else _old_home(path, record, moves)
            if old is not None and not old.exists():
                record.moves.append((str(old), name))
        row.done = len(record.moves)
        self._store.save(row)

    async def _save_play_states(self, row: TidyRow, undoing: bool) -> None:
        """Read again before undoing, so that what was watched since is kept."""
        items = row.record.items
        now = {item.item_id: item.item_id for item in items}
        if undoing:
            now = await self._items_now(row)
        for item in items:
            item_id = now.get(item.item_id)
            if item_id is None:
                continue
            found = await self._patiently(partial(self._jellyfin.play_states, item_id))
            if found.playing:
                raise _CannotMoveError(BEING_WATCHED)
            settled = row.state is TidyState.DONE and not row.detail
            before = [] if settled else item.play_states
            item.play_states = newest([*before, *found.states])
        self._store.save(row)

    async def _items_now(self, row: TidyRow) -> dict[str, str]:
        """The item each old one is now, for a title that is renamed."""
        moves = _moves(row.record)
        for attempt in range(ATTEMPTS):
            if attempt:
                await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            listed = await self._listed()
            now, complete = {}, True
            for item in row.record.items:
                paths = [_after(Path(video), moves) for video in item.videos]
                there = [path for path in paths if path.exists()]
                titles = [listed[_fold(path)] for path in there if _fold(path) in listed]
                if titles:
                    now[item.item_id] = titles[0].item_id
                complete &= bool(titles) or not there
            if complete or row.state is not TidyState.DONE:
                # One that Jellyfin never listed has only what was saved before.
                return now
        raise _CannotMoveError(NOT_LISTED_NOW)

    def _name_job_files(self, record: TidyRecord) -> None:
        """A movie job from before placed files were recorded owns its whole
        folder; once copies are joined, deleting it would take the others."""
        sources = [Path(folder) for folder in record.folders]
        if len(sources) == 1:
            return
        for job in self._jobs.list_jobs():
            if job.files_known or job.media_type is not MediaType.MOVIE or not job.dest_path:
                continue
            folder = Path(job.dest_path)
            if folder in sources and folder.is_dir():
                own = [str(entry) for entry in sorted(folder.iterdir())]
                self._jobs.update_job(job.id, placed_paths=own)

    def _point_jobs(self, record: TidyRecord) -> None:
        """Each job's folder is the one its files are in now."""
        root, target = Path(record.root), Path(record.target)
        folders = [target, *(Path(f) for f in record.folders if Path(f) not in (root, target))]
        there = [folder for folder in folders if folder.is_dir()]
        for job in self._jobs.list_jobs():
            if not job.dest_path or Path(job.dest_path) not in {*folders}:
                continue
            placed = [Path(path) for path in job.placed_paths]
            holding = [f for path in placed for f in folders if f in path.parents]
            # Without a list of its files, a job has the one folder there is.
            dest = str(next(iter([*holding, *there]), job.dest_path))
            if dest != job.dest_path:
                self._jobs.update_job(job.id, dest_path=dest)

    async def _tell_jellyfin(self, record: TidyRecord, undoing: bool) -> None:
        """Jellyfin also watches the folders itself, so a failure here only costs time."""
        root = Path(record.root)
        old = [Path(f) for f in record.folders if Path(f) != root]
        videos = (Path(video) for item in record.items for video in item.videos)
        old += [video for video in videos if video.parent == root]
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

    async def _listed(self) -> dict[str, LibraryTitle]:
        return await asyncio.to_thread(_by_video, await self._patiently(self._library))

    def _checking(self, run: TidyRunRow) -> list[TidyRow]:
        return [r for r in self._store.rows(run.id) if r.state is TidyState.CHECKING]

    async def _settle(self, run: TidyRunRow) -> None:
        waited, attempts = 0.0, Counter[int]()
        incomplete = False
        while rows := self._checking(run):
            try:
                listed = await asyncio.to_thread(_by_video, await self._library())
                for row in rows:
                    found = await asyncio.to_thread(_found, row.record, listed, run.undoing)
                    if found is None:
                        continue
                    await asyncio.to_thread(_check_media, Path(row.record.root))
                    left = await self._restore(row, found)
                    attempts[row.id] += 1
                    # Read back once more: Jellyfin may still be replacing the item.
                    if left is None or attempts[row.id] >= ATTEMPTS:
                        notes = [row.detail, NOT_RESTORED.format(count=left) if left else ""]
                        state = TidyState.UNDONE if run.undoing else TidyState.DONE
                        self._store.set_state(row.id, state, ". ".join(filter(None, notes)))
                        incomplete |= bool(left)
            except AppException as error:
                # Busy scanning, most likely.
                app_logger.info("Tidy names tries again: %s", error.detail)
            left_over = self._checking(run)
            if not left_over:
                break
            if waited >= CHECK_LIMIT_SECONDS:
                names = ", ".join(row.record.view.title for row in left_over)
                raise _refuse(NOT_LISTED.format(titles=names))
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            waited += CHECK_INTERVAL_SECONDS
        if incomplete:
            raise _refuse(SOME_NOT_RESTORED)

    async def _restore(self, row: TidyRow, found: dict[str, str]) -> int | None:
        """Puts play states back on the item each old one has become. None when
        all of them were there already, else how many were not."""
        missing = restored = 0
        for item_id in dict.fromkeys(found.values()):
            items = [item for item in row.record.items if found.get(item.item_id) == item_id]
            states = newest([state for item in items for state in item.play_states])
            if states:
                result = await self._jellyfin.restore_play_states(item_id, states)
                missing += len(result.missing)
                restored += result.restored
        return missing + restored or None


def _check_media(root: Path) -> None:
    """Without its drive, every title would look as if it had been deleted."""
    if not root.is_dir() or not any(root.iterdir()):
        raise _refuse(NO_MEDIA)


def _fold(path: Path) -> str:
    return str(path).casefold()


def _in_torrent(
    in_torrents: set[str], root: Path, folders: Iterable[Path], moves: Iterable[Move]
) -> bool:
    if any(_fold(old) in in_torrents for old, _ in moves):
        return True
    own = {_fold(folder) for folder in folders if folder != root}
    above = {_fold(parent) for folder in folders if folder != root for parent in folder.parents}
    return any(
        path in own or path in above or any(_fold(p) in own for p in Path(path).parents)
        for path in in_torrents
    )


def _old_home(path: Path, record: TidyRecord, moves: list[Move]) -> Path | None:
    """Where a file that came after the rename belongs under the old names.
    None when it is fine where it is or moves along anyway."""
    if any(new in path.parents for _, new in moves):
        return None
    of_video = [
        (old, new)
        for old, new in moves
        if new.parent == path.parent and path.name.startswith((f"{new.stem}.", f"{new.stem}-"))
    ]
    if of_video:
        old, new = max(of_video, key=lambda move: len(move[1].stem))
        home = old.parent / (old.stem + path.name[len(new.stem) :])
        return home if home != path else None
    root, target = Path(record.root), Path(record.target)
    folder = next((Path(f) for f in record.folders if Path(f) != root), None)
    if folder is None or target in map(Path, record.folders):
        return None
    return folder / path.relative_to(target)


def _by_video(library: list[LibraryEntry]) -> dict[str, LibraryTitle]:
    found = ((local_path(f.path, e.title.media_type), e.title) for e in library for f in e.files)
    return {_fold(path): title for path, title in found if path is not None}


def _found(
    record: TidyRecord, listed: dict[str, LibraryTitle], undoing: bool
) -> dict[str, str] | None:
    """The item every old one is now, or None while Jellyfin is not there yet.
    One whose files were deleted since is left out."""
    moves = _moves(record)
    now: dict[str, str] = {}
    for item in record.items:
        paths = [Path(video) for video in item.videos]
        if not undoing:
            paths = [_after(path, moves) for path in paths]
        titles = [listed.get(_fold(path)) for path in paths if path.exists()]
        if not titles:
            continue
        ids = {title.item_id for title in titles if title and title.tmdb_id == record.view.tmdb_id}
        if any(title is None for title in titles) or len(ids) != 1:
            return None
        now[item.item_id] = ids.pop()
    if not undoing and len(set(now.values())) > 1:
        return None
    return now

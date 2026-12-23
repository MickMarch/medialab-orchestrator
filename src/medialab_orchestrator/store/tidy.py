"""Runs of Tidy names. Everything needed to finish or undo a title is written
down before its first file moves: every move, where its videos were, and what
each user had watched of it."""

from datetime import UTC, datetime

from medialab_contracts import PlayState, TidyState, TidyTitle
from pydantic import BaseModel, TypeAdapter

from medialab_orchestrator.store.jobs import JobStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tidy_run (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    undoing    INTEGER NOT NULL DEFAULT 0,
    stopped    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tidy_title (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES tidy_run (id) ON DELETE CASCADE,
    state  TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    done   INTEGER NOT NULL DEFAULT 0,
    record TEXT NOT NULL
);
"""


class TidyItem(BaseModel):
    """One Jellyfin item as it was before the rename."""

    item_id: str
    videos: list[str]
    play_states: list[PlayState] = []


class TidyRecord(BaseModel):
    view: TidyTitle
    root: str
    target: str
    folders: list[str]
    moves: list[tuple[str, str]]
    items: list[TidyItem]
    before: list[str] = []
    """Everything in ``folders`` when the moves were planned."""
    after: list[str] = []
    """Everything in ``target`` once they were made."""


class TidyRow(BaseModel):
    id: int
    state: TidyState
    detail: str = ""
    done: int = 0
    """How many of the moves are made now."""
    record: TidyRecord


class TidyRunRow(BaseModel):
    id: int
    started_at: datetime
    undoing: bool
    stopped: str


_RUN = TypeAdapter(TidyRunRow)


class TidyStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    def create_run(self, records: list[TidyRecord]) -> int:
        with self._jobs.transaction() as cur:
            cur.execute(
                "INSERT INTO tidy_run (started_at) VALUES (?)",
                (datetime.now(UTC).isoformat(timespec="seconds"),),
            )
            run_id = int(cur.lastrowid or 0)
            cur.executemany(
                "INSERT INTO tidy_title (run_id, state, record) VALUES (?, ?, ?)",
                [(run_id, TidyState.WAITING.value, r.model_dump_json()) for r in records],
            )
        return run_id

    def last_run(self) -> TidyRunRow | None:
        with self._jobs.transaction() as cur:
            row = cur.execute("SELECT * FROM tidy_run ORDER BY id DESC LIMIT 1").fetchone()
        return _RUN.validate_python(dict(row)) if row else None

    def rows(self, run_id: int) -> list[TidyRow]:
        with self._jobs.transaction() as cur:
            found = cur.execute(
                "SELECT * FROM tidy_title WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        return [
            TidyRow(
                id=row["id"],
                state=row["state"],
                detail=row["detail"],
                done=row["done"],
                record=TidyRecord.model_validate_json(row["record"]),
            )
            for row in found
        ]

    def set_state(self, row_id: int, state: TidyState, detail: str = "") -> None:
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE tidy_title SET state = ?, detail = ? WHERE id = ?",
                (state.value, detail, row_id),
            )

    def save(self, row: TidyRow) -> None:
        """What is recorded of the title and how many moves are made, together."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE tidy_title SET record = ?, done = ? WHERE id = ?",
                (row.record.model_dump_json(), row.done, row.id),
            )

    def set_done(self, row_id: int, done: int) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("UPDATE tidy_title SET done = ? WHERE id = ?", (done, row_id))

    def set_undoing(self, run_id: int) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("UPDATE tidy_run SET undoing = 1 WHERE id = ?", (run_id,))

    def set_stopped(self, run_id: int, reason: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("UPDATE tidy_run SET stopped = ? WHERE id = ?", (reason, run_id))

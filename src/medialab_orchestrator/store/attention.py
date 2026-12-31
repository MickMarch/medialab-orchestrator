"""What is remembered about the items that need somebody, and the titles that people
are done with. The other items are read from the downloads and shows themselves.

The tables live in the job database.
"""

import sqlite3
from collections.abc import Collection
from datetime import UTC, datetime
from typing import NamedTuple

from medialab_contracts import MediaType

from medialab_orchestrator.store.jobs import JobStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS attention_item (
    id         TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    told_at    TEXT,
    asked_at   TEXT
);
CREATE TABLE IF NOT EXISTS done_with (
    item_id    TEXT PRIMARY KEY,
    media_type TEXT    NOT NULL,
    tmdb_id    INTEGER,
    title      TEXT    NOT NULL,
    year       TEXT,
    size_bytes INTEGER NOT NULL,
    owner_id   TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);
"""


class Mark(NamedTuple):
    """What is remembered about one item while it is open."""

    first_seen: datetime
    is_told: bool = False
    """The admins got a message about it."""
    is_asked: bool = False
    """Whose download it is handed it to an admin."""


class DoneWith(NamedTuple):
    item_id: str
    media_type: MediaType
    tmdb_id: int | None
    title: str
    year: str | None
    size_bytes: int
    owner_id: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AttentionStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        self.being_handled: set[str] = set()
        """Items that somebody pressed a button of, until that is done."""
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    def marks(self) -> dict[str, Mark]:
        with self._jobs.transaction() as cur:
            rows = cur.execute("SELECT * FROM attention_item").fetchall()
        return {
            row["id"]: Mark(
                first_seen=datetime.fromisoformat(row["first_seen"]),
                is_told=row["told_at"] is not None,
                is_asked=row["asked_at"] is not None,
            )
            for row in rows
        }

    def keep(self, open_ids: Collection[str]) -> dict[str, Mark]:
        """Remember these, and forget every other: one that comes back is new. An item
        can be off the list for as long as somebody deals with it."""
        with self._jobs.transaction() as cur:
            known = {row["id"] for row in cur.execute("SELECT id FROM attention_item")}
            gone = known - set(open_ids) - self.being_handled
            cur.executemany("DELETE FROM attention_item WHERE id = ?", [(i,) for i in gone])
            self._remember(cur, set(open_ids) - known)
        return self.marks()

    @staticmethod
    def _remember(cur: sqlite3.Cursor, ids: Collection[str]) -> None:
        cur.executemany(
            "INSERT OR IGNORE INTO attention_item (id, first_seen) VALUES (?, ?)",
            [(item_id, _now()) for item_id in ids],
        )

    def told(self, ids: Collection[str]) -> None:
        with self._jobs.transaction() as cur:
            cur.executemany(
                "UPDATE attention_item SET told_at = ? WHERE id = ?", [(_now(), i) for i in ids]
            )

    def ask_admin(self, item_id: str) -> None:
        with self._jobs.transaction() as cur:
            self._remember(cur, [item_id])
            cur.execute("UPDATE attention_item SET asked_at = ? WHERE id = ?", (_now(), item_id))

    def forget(self, item_id: str) -> None:
        """It was dealt with. Should it come back, it is new."""
        with self._jobs.transaction() as cur:
            cur.execute("DELETE FROM attention_item WHERE id = ?", (item_id,))


class DoneWithStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    def add(self, title: DoneWith) -> None:
        """Whoever said it first stays."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO done_with (item_id, media_type, tmdb_id, title, year,"
                " size_bytes, owner_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (*title, _now()),
            )

    def all(self) -> list[DoneWith]:
        with self._jobs.transaction() as cur:
            rows = cur.execute("SELECT * FROM done_with ORDER BY created_at, rowid").fetchall()
        return [
            DoneWith(
                item_id=row["item_id"],
                media_type=MediaType(row["media_type"]),
                tmdb_id=row["tmdb_id"],
                title=row["title"],
                year=row["year"],
                size_bytes=row["size_bytes"],
                owner_id=row["owner_id"],
            )
            for row in rows
        ]

    def drop(self, item_id: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("DELETE FROM done_with WHERE item_id = ?", (item_id,))

    def change_owner(self, before: str, after: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("UPDATE done_with SET owner_id = ? WHERE owner_id = ?", (after, before))

"""The updates of the notification centre: news about followed titles and
finished downloads. Lives in the job database and is written in the same step
as the Discord messages, but does not depend on anyone getting those.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from medialab_contracts import MediaType, Notification, NotificationKind

from medialab_orchestrator.store.jobs import JobStore

RETENTION = timedelta(days=90)
_NO_POSTER = ""
_NOBODY = ""
"""Whoever has no name, such as with the emergency key."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notification (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT    NOT NULL UNIQUE,
    kind        TEXT    NOT NULL,
    media_type  TEXT    NOT NULL,
    tmdb_id     INTEGER,
    title       TEXT    NOT NULL,
    text        TEXT    NOT NULL,
    poster_path TEXT,
    created_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_seen (
    id    INTEGER PRIMARY KEY CHECK (id = 1),
    up_to INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_seen_by (
    who   TEXT PRIMARY KEY,
    up_to INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class Update:
    source: str
    """A job or a change; the same one is stored once."""
    kind: NotificationKind
    media_type: MediaType
    tmdb_id: int | None
    title: str
    text: str
    poster_path: str | None = None


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


class NotificationStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    @staticmethod
    def add(cur: sqlite3.Cursor, updates: Sequence[Update]) -> None:
        now = datetime.now(UTC)
        cur.execute("DELETE FROM notification WHERE created_at < ?", (_stamp(now - RETENTION),))
        cur.executemany(
            "INSERT OR IGNORE INTO notification"
            " (source, kind, media_type, tmdb_id, title, text, poster_path, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    update.source,
                    update.kind.value,
                    update.media_type.value,
                    update.tmdb_id,
                    update.title,
                    update.text,
                    update.poster_path,
                    _stamp(now),
                )
                for update in updates
            ],
        )

    def list(self, who: str | None = None) -> list[Notification]:
        """Newest first, with what is new to this person."""
        oldest = _stamp(datetime.now(UTC) - RETENTION)
        with self._jobs.transaction() as cur:
            seen = self._seen(cur, who)
            rows = cur.execute(
                "SELECT * FROM notification WHERE created_at >= ? ORDER BY id DESC", (oldest,)
            ).fetchall()
        return [
            Notification(
                id=row["id"],
                kind=NotificationKind(row["kind"]),
                media_type=MediaType(row["media_type"]),
                tmdb_id=row["tmdb_id"],
                title=row["title"],
                text=row["text"],
                poster_path=row["poster_path"] or None,
                created_at=row["created_at"],
                is_new=row["id"] > seen,
            )
            for row in rows
        ]

    def ready_jobs(self, since: datetime) -> dict[str, datetime]:
        """The jobs that finished since then and when, newest first."""
        with self._jobs.transaction() as cur:
            rows = cur.execute(
                "SELECT source, created_at FROM notification WHERE kind = ? AND created_at >= ?"
                " ORDER BY id DESC",
                (NotificationKind.READY.value, _stamp(since)),
            ).fetchall()
        return {row["source"]: datetime.fromisoformat(row["created_at"]) for row in rows}

    def new_count(self, who: str | None = None) -> int:
        oldest = _stamp(datetime.now(UTC) - RETENTION)
        with self._jobs.transaction() as cur:
            return int(
                cur.execute(
                    "SELECT COUNT(*) FROM notification WHERE id > ? AND created_at >= ?",
                    (self._seen(cur, who), oldest),
                ).fetchone()[0]
            )

    def mark_seen(self, up_to: int, who: str | None = None) -> None:
        """Never backwards, and never past what exists: ids to come stay new."""
        with self._jobs.transaction() as cur:
            newest = cur.execute("SELECT COALESCE(MAX(id), 0) FROM notification").fetchone()[0]
            cur.execute(
                "INSERT INTO notification_seen_by (who, up_to) VALUES (?, ?)"
                " ON CONFLICT (who) DO UPDATE SET up_to = MAX(up_to, excluded.up_to)",
                (who or _NOBODY, min(up_to, newest)),
            )

    def without_poster(self, limit: int) -> Sequence[tuple[MediaType, int]]:
        """The newest titles whose poster was not looked up yet."""
        with self._jobs.transaction() as cur:
            rows = cur.execute(
                "SELECT media_type, tmdb_id FROM notification"
                " WHERE poster_path IS NULL AND tmdb_id IS NOT NULL"
                " GROUP BY media_type, tmdb_id ORDER BY MAX(id) DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [(MediaType(row["media_type"]), row["tmdb_id"]) for row in rows]

    def set_poster(self, media_type: MediaType, tmdb_id: int, poster_path: str | None) -> None:
        """``None`` for a title that has no poster, which is not looked up again."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE notification SET poster_path = ?"
                " WHERE media_type = ? AND tmdb_id = ? AND poster_path IS NULL",
                (poster_path or _NO_POSTER, media_type.value, tmdb_id),
            )

    @staticmethod
    def _seen(cur: sqlite3.Cursor, who: str | None) -> int:
        """Until somebody looked themselves, what was seen before people had names."""
        row = cur.execute(
            "SELECT up_to FROM notification_seen_by WHERE who = ?", (who or _NOBODY,)
        ).fetchone()
        if row is None:
            row = cur.execute("SELECT up_to FROM notification_seen").fetchone()
        return int(row["up_to"]) if row is not None else 0

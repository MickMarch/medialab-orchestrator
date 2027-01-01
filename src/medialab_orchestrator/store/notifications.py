"""The updates of the notification centre: news about followed titles and
finished downloads. Lives in the job database and is written in the same step
as the Discord messages, but does not depend on anyone getting those.
"""

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from medialab_contracts import MediaType, Notification, NotificationKind, NotificationPart

from medialab_orchestrator.store.jobs import JobStore

RETENTION = timedelta(days=90)
TOGETHER_WITHIN = timedelta(hours=24)
"""An episode joins the earlier ones of its season when it comes this soon after the last."""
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


_SELECT = (
    "SELECT notification.*, pipeline_job.season, pipeline_job.episode FROM notification"
    " LEFT JOIN pipeline_job ON pipeline_job.id = notification.source"
    " AND notification.kind = ? WHERE notification.created_at >= ?"
)


def _by_season(rows: Iterable[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    """The rows, newest first, with the episodes of a season that came in together
    in one list, in the place of the newest."""
    groups: list[list[sqlite3.Row]] = []
    latest: dict[tuple[int, int], list[sqlite3.Row]] = {}
    for row in rows:
        if not row["tmdb_id"] or row["season"] is None or row["episode"] is None:
            groups.append([row])
            continue
        key = (row["tmdb_id"], row["season"])
        group = latest.get(key)
        if group is None or _when(group[-1]) - _when(row) > TOGETHER_WITHIN:
            latest[key] = group = []
            groups.append(group)
        group.append(row)
    return groups


def _when(row: sqlite3.Row) -> datetime:
    return datetime.fromisoformat(row["created_at"])


def _parts(group: list[sqlite3.Row], seen: int) -> list[NotificationPart]:
    """An episode that was downloaded again counts once, as its newest."""
    newest: dict[int, sqlite3.Row] = {}
    for row in group:
        newest.setdefault(row["episode"], row)
    if len(newest) < 2:  # noqa: PLR2004 - several
        return []
    return [
        NotificationPart(
            id=row["id"],
            episode=episode,
            created_at=row["created_at"],
            is_new=row["id"] > seen,
        )
        for episode, row in newest.items()
    ]


def _notification(group: list[sqlite3.Row], seen: int) -> Notification:
    row, parts = group[0], _parts(group, seen)
    text = row["text"]
    if parts:
        text = f"{row['title']} Season {row['season']}: {len(parts)} episodes are ready to watch"
    return Notification(
        id=row["id"],
        kind=NotificationKind(row["kind"]),
        media_type=MediaType(row["media_type"]),
        tmdb_id=row["tmdb_id"],
        title=row["title"],
        text=text,
        poster_path=next((r["poster_path"] for r in group if r["poster_path"]), None),
        created_at=row["created_at"],
        is_new=row["id"] > seen,
        parts=parts,
    )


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
                f"{_SELECT} ORDER BY notification.id DESC", (NotificationKind.READY.value, oldest)
            ).fetchall()
        return [_notification(group, seen) for group in _by_season(rows)]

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
            # What is new is the newest, so nothing in between is missed by grouping it alone.
            rows = cur.execute(
                f"{_SELECT} AND notification.id > ? ORDER BY notification.id DESC",
                (NotificationKind.READY.value, oldest, self._seen(cur, who)),
            ).fetchall()
        return len(_by_season(rows))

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

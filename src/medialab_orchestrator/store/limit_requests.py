"""Downloads that would pass a limit of a general user, until an admin decides.

One per scope: the rest of a title on the list, or the season or episode that was
asked for by itself. The table lives in the job database.
"""

import sqlite3
from datetime import UTC, datetime
from typing import NamedTuple

from medialab_contracts import LimitReason, MediaType

from medialab_orchestrator.store.jobs import JobStore

# A NULL would be different from every other one in a primary key.
_NONE = -1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS limit_request (
    media_type TEXT    NOT NULL,
    tmdb_id    INTEGER NOT NULL,
    season     INTEGER NOT NULL,
    episode    INTEGER NOT NULL,
    is_listed  INTEGER NOT NULL,
    title      TEXT    NOT NULL,
    year       INTEGER,
    owner_id   TEXT    NOT NULL,
    reason     TEXT    NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (media_type, tmdb_id, season, episode)
);
"""


class LimitRequest(NamedTuple):
    media_type: MediaType
    tmdb_id: int
    season: int | None
    episode: int | None
    is_listed: bool
    """The rest of a title on the list, which is looked for again by itself."""
    title: str
    year: int | None
    owner_id: str
    reason: LimitReason
    size_bytes: int


def _stored(number: int | None) -> int:
    return _NONE if number is None else number


def _read(number: int) -> int | None:
    return None if number == _NONE else number


def _request(row: sqlite3.Row) -> LimitRequest:
    return LimitRequest(
        media_type=MediaType(row["media_type"]),
        tmdb_id=row["tmdb_id"],
        season=_read(row["season"]),
        episode=_read(row["episode"]),
        is_listed=bool(row["is_listed"]),
        title=row["title"],
        year=row["year"],
        owner_id=row["owner_id"],
        reason=LimitReason(row["reason"]),
        size_bytes=row["size_bytes"],
    )


class LimitRequestStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    def ask(self, request: LimitRequest) -> None:
        """Asking again keeps when it was first asked."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "INSERT INTO limit_request (media_type, tmdb_id, season, episode, is_listed,"
                " title, year, owner_id, reason, size_bytes, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (media_type, tmdb_id, season, episode) DO UPDATE SET"
                # Whoever asked first keeps it, unless it is about the title on the list.
                " owner_id = CASE WHEN excluded.is_listed THEN excluded.owner_id ELSE owner_id END,"
                " is_listed = is_listed OR excluded.is_listed,"
                " title = excluded.title, year = excluded.year, reason = excluded.reason,"
                " size_bytes = excluded.size_bytes",
                (
                    request.media_type.value,
                    request.tmdb_id,
                    _stored(request.season),
                    _stored(request.episode),
                    request.is_listed,
                    request.title,
                    request.year,
                    request.owner_id,
                    request.reason.value,
                    request.size_bytes,
                    datetime.now(UTC).isoformat(timespec="seconds"),
                ),
            )

    def all(self) -> list[LimitRequest]:
        with self._jobs.transaction() as cur:
            rows = cur.execute("SELECT * FROM limit_request ORDER BY created_at, rowid").fetchall()
        return [_request(row) for row in rows]

    def get(
        self, media_type: MediaType, tmdb_id: int, season: int | None, episode: int | None
    ) -> LimitRequest | None:
        scope = media_type, tmdb_id, season, episode
        return next((request for request in self.all() if request[:4] == scope), None)

    def drop(self, request: LimitRequest) -> bool:
        """Whether it was still there."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "DELETE FROM limit_request"
                " WHERE media_type = ? AND tmdb_id = ? AND season = ? AND episode = ?",
                (
                    request.media_type.value,
                    request.tmdb_id,
                    _stored(request.season),
                    _stored(request.episode),
                ),
            )
            return cur.rowcount > 0

    def drop_listed(self, media_type: MediaType, tmdb_id: int) -> None:
        with self._jobs.transaction() as cur:
            cur.execute(
                "DELETE FROM limit_request WHERE media_type = ? AND tmdb_id = ? AND is_listed",
                (media_type.value, tmdb_id),
            )

    def drop_title(self, media_type: MediaType, tmdb_id: int, owner_id: str | None) -> None:
        """Everything asked for this title, by one person or by anyone."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "DELETE FROM limit_request WHERE media_type = ? AND tmdb_id = ?"
                " AND (? IS NULL OR owner_id = ?)",
                (media_type.value, tmdb_id, owner_id, owner_id),
            )

    def change_owner(self, before: str, after: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("UPDATE limit_request SET owner_id = ? WHERE owner_id = ?", (after, before))

"""Seasons and episodes that were asked for by themselves, until they are on their way.

A title on the list is looked for by its follow; this is for what is not. The table
lives in the job database, so a restart forgets nothing.
"""

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import NamedTuple

from medialab_contracts import MissReason

from medialab_orchestrator.store.jobs import JobStore

# A NULL would be different from every other one in a primary key.
_WHOLE_SEASON = -1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wish (
    tmdb_id     INTEGER NOT NULL,
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,
    title       TEXT    NOT NULL,
    year        INTEGER,
    owner_id    TEXT,
    is_simple   INTEGER NOT NULL,
    asked_at    TEXT    NOT NULL,
    searched_at TEXT,
    reason      TEXT,
    PRIMARY KEY (tmdb_id, season, episode)
);
"""


class Wish(NamedTuple):
    tmdb_id: int
    season: int
    episode: int | None
    """``None`` for the whole season."""
    title: str
    year: int | None
    owner_id: str | None
    is_simple: bool
    """Asked by a general user, whose limits count."""
    asked_at: datetime
    searched_at: datetime | None = None
    reason: MissReason | None = None
    """Why the last search took no copy."""

    def covers(self, season: int, episode: int) -> bool:
        return self.season == season and self.episode in (None, episode)


def _key(wish: Wish) -> tuple[int, int, int]:
    return wish.tmdb_id, wish.season, _WHOLE_SEASON if wish.episode is None else wish.episode


def _wish(row: sqlite3.Row) -> Wish:
    searched_at, reason = row["searched_at"], row["reason"]
    return Wish(
        tmdb_id=row["tmdb_id"],
        season=row["season"],
        episode=None if row["episode"] == _WHOLE_SEASON else row["episode"],
        title=row["title"],
        year=row["year"],
        owner_id=row["owner_id"],
        is_simple=bool(row["is_simple"]),
        asked_at=datetime.fromisoformat(row["asked_at"]),
        searched_at=datetime.fromisoformat(searched_at) if searched_at else None,
        reason=MissReason(reason) if reason else None,
    )


class WishStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    def ask(self, wishes: Iterable[Wish]) -> None:
        """What is asked for already stays with whoever was first, and is searched again."""
        with self._jobs.transaction() as cur:
            self._ask(cur, wishes)

    @staticmethod
    def _ask(cur: sqlite3.Cursor, wishes: Iterable[Wish]) -> None:
        cur.executemany(
            "INSERT INTO wish (tmdb_id, season, episode, title, year, owner_id, is_simple,"
            " asked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (tmdb_id, season, episode) DO UPDATE SET searched_at = NULL",
            [
                (
                    *_key(wish),
                    wish.title,
                    wish.year,
                    wish.owner_id,
                    wish.is_simple,
                    wish.asked_at.isoformat(),
                )
                for wish in wishes
            ],
        )

    def all(self, tmdb_id: int | None = None) -> list[Wish]:
        """In the order they were asked for."""
        with self._jobs.transaction() as cur:
            rows = cur.execute(
                "SELECT * FROM wish WHERE ? IS NULL OR tmdb_id = ?"
                " ORDER BY asked_at, season, episode",
                (tmdb_id, tmdb_id),
            ).fetchall()
        return [_wish(row) for row in rows]

    def drop(self, wish: Wish) -> bool:
        """Whether it was still there."""
        with self._jobs.transaction() as cur:
            return self._drop(cur, wish)

    @staticmethod
    def _drop(cur: sqlite3.Cursor, wish: Wish) -> bool:
        cur.execute("DELETE FROM wish WHERE tmdb_id = ? AND season = ? AND episode = ?", _key(wish))
        return cur.rowcount > 0

    def split(self, season: Wish, episodes: Iterable[int]) -> None:
        """Ask for these episodes instead of the season, unless it was called off."""
        with self._jobs.transaction() as cur:
            if self._drop(cur, season):
                self._ask(cur, [season._replace(episode=episode) for episode in episodes])

    def change_owner(self, before: str, after: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute("UPDATE wish SET owner_id = ? WHERE owner_id = ?", (after, before))

    def missed(self, wish: Wish, reason: MissReason | None) -> None:
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE wish SET searched_at = ?, reason = ?"
                " WHERE tmdb_id = ? AND season = ? AND episode = ?",
                (datetime.now(UTC).isoformat(), reason.value if reason else None, *_key(wish)),
            )

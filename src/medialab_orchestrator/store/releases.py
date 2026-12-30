"""The release dates of everything followed, as last read from TMDB.

Lives in the job database and is written in one step with the messages the
reading leads to, so a change is told once. A date that TMDB no longer lists is
kept, unlisted: when it returns elsewhere it has moved, and is not new.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from medialab_contracts import MediaType, NoticeDetail, ReleaseKind, TitleEnding, WatchlistItem

from medialab_orchestrator.services.release_news import (
    KnownRelease,
    Release,
    ReleaseKey,
    announced_news,
    ending_news,
    movie_out_news,
    news_of,
)
from medialab_orchestrator.store.jobs import JobStore
from medialab_orchestrator.store.notices import NoticeStore

# An episode can be numbered 0.
_NO_NUMBER = -1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS release_reading (
    media_type TEXT    NOT NULL,
    tmdb_id    INTEGER NOT NULL,
    read_at    TEXT    NOT NULL,
    read_on    TEXT    NOT NULL,
    ending     TEXT,
    is_out     INTEGER NOT NULL,
    PRIMARY KEY (media_type, tmdb_id)
);
CREATE TABLE IF NOT EXISTS release_date (
    media_type TEXT    NOT NULL,
    tmdb_id    INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    season     INTEGER NOT NULL,
    episode    INTEGER NOT NULL,
    day        TEXT    NOT NULL,
    is_listed  INTEGER NOT NULL,
    was_out    INTEGER NOT NULL,
    PRIMARY KEY (media_type, tmdb_id, kind, season, episode)
);
"""

# Columns added after the first release, applied at startup.
_ADDED_COLUMNS: dict[str, str] = {
    "awaited_season": "INTEGER",
    "is_rest": "INTEGER NOT NULL DEFAULT 0",
    "last_episode_on": "TEXT",
    "is_complete": "INTEGER NOT NULL DEFAULT 0",
    "seasons": "TEXT",
}

TitleKey = tuple[MediaType, int]


@dataclass(frozen=True)
class Awaited:
    """What a show without a date waits for; see ``UndatedTitle``."""

    season: int | None = None
    is_rest: bool = False
    last_episode_on: date | None = None


@dataclass(frozen=True)
class Reading:
    """What TMDB says about one followed title now."""

    item: WatchlistItem
    releases: Sequence[Release]
    ending: TitleEnding | None = None
    """Set when nothing more is to come."""
    out_since: date | None = None
    """Set for a movie that is out at home."""
    awaited: Awaited = Awaited()
    seasons: frozenset[int] | None = None
    """Every season listed of a show, with or without a date."""


@dataclass(frozen=True)
class KnownTitle:
    read_at: datetime
    read_on: date
    """The day at home of the reading."""
    ending: TitleEnding | None
    is_out: bool
    """A movie that was out at home at some reading, and has no later date since."""
    releases: dict[ReleaseKey, KnownRelease]
    awaited: Awaited
    is_complete: bool
    """False for a reading of an older version, which lacks ``awaited``."""
    seasons: frozenset[int] | None
    """Every season ever listed; ``None`` for a movie, and for a reading of an
    older version."""


def _number(stored: int) -> int | None:
    return None if stored == _NO_NUMBER else stored


def _is_out(reading: Reading, known: KnownTitle | None, today: date) -> bool:
    """A date that vanishes and returns does not make a movie come out twice."""
    if reading.out_since is not None:
        return True
    is_ahead = any(r.kind is ReleaseKind.HOME and r.day > today for r in reading.releases)
    return known is not None and known.is_out and not is_ahead


def _seasons(reading: Reading, known: KnownTitle | None) -> str | None:
    """A season that vanishes and returns is not announced twice."""
    if reading.seasons is None:
        return None
    before = (known.seasons if known is not None else None) or frozenset()
    return json.dumps(sorted(before | reading.seasons))


class ReleaseStore:
    def __init__(self, jobs: JobStore, notices: NoticeStore) -> None:
        self._jobs = jobs
        self._notices = notices
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)
            present = {row["name"] for row in cur.execute("PRAGMA table_info(release_reading)")}
            for column, definition in _ADDED_COLUMNS.items():
                if column not in present:
                    cur.execute(f"ALTER TABLE release_reading ADD COLUMN {column} {definition}")

    def known(self) -> dict[TitleKey, KnownTitle]:
        with self._jobs.transaction() as cur:
            readings = cur.execute("SELECT * FROM release_reading").fetchall()
            dates = cur.execute("SELECT * FROM release_date").fetchall()
        titles = {
            (MediaType(row["media_type"]), row["tmdb_id"]): KnownTitle(
                read_at=datetime.fromisoformat(row["read_at"]),
                read_on=date.fromisoformat(row["read_on"]),
                ending=TitleEnding(row["ending"]) if row["ending"] else None,
                is_out=bool(row["is_out"]),
                releases={},
                awaited=Awaited(
                    season=row["awaited_season"],
                    is_rest=bool(row["is_rest"]),
                    last_episode_on=(
                        date.fromisoformat(row["last_episode_on"])
                        if row["last_episode_on"]
                        else None
                    ),
                ),
                is_complete=bool(row["is_complete"]),
                seasons=frozenset(json.loads(row["seasons"])) if row["seasons"] else None,
            )
            for row in readings
        }
        for row in dates:
            release = KnownRelease(
                kind=ReleaseKind(row["kind"]),
                day=date.fromisoformat(row["day"]),
                season=_number(row["season"]),
                episode=_number(row["episode"]),
                is_listed=bool(row["is_listed"]),
                was_out=bool(row["was_out"]),
            )
            titles[MediaType(row["media_type"]), row["tmdb_id"]].releases[release.key] = release
        return titles

    def complete(self, reading: Reading) -> None:
        """Add only what a reading of an older version lacks. Its dates stay, so
        a change in them is told by the next daily reading."""
        awaited = reading.awaited
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE release_reading SET awaited_season = ?, is_rest = ?, last_episode_on = ?,"
                " is_complete = 1 WHERE media_type = ? AND tmdb_id = ?",
                (
                    awaited.season,
                    awaited.is_rest,
                    awaited.last_episode_on and awaited.last_episode_on.isoformat(),
                    reading.item.media_type.value,
                    reading.item.tmdb_id,
                ),
            )

    def record(self, readings: Sequence[Reading], *, today: date, detail: NoticeDetail) -> None:
        """Remember the readings and store the news in them, or do neither. The
        first reading of a title has no news."""
        before = self.known()
        now = datetime.now(UTC).isoformat(timespec="seconds")
        news = []
        with self._jobs.transaction() as cur:
            for reading in readings:
                item, awaited = reading.item, reading.awaited
                title = (item.media_type.value, item.tmdb_id)
                known = before.get((item.media_type, item.tmdb_id))
                if known is not None:
                    news += news_of(
                        item,
                        reading.releases,
                        known.releases,
                        today=today,
                        is_out=reading.out_since is not None,
                    )
                    news += announced_news(item, reading.releases, reading.seasons, known.seasons)
                    news += movie_out_news(
                        item, reading.out_since, was_out=known.is_out, today=today
                    )
                    news += ending_news(item, reading.ending, known.ending, today=today)
                cur.execute(
                    "INSERT OR REPLACE INTO release_reading (media_type, tmdb_id, read_at, read_on,"
                    " ending, is_out, awaited_season, is_rest, last_episode_on, seasons,"
                    " is_complete) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        *title,
                        now,
                        today.isoformat(),
                        reading.ending.value if reading.ending else None,
                        _is_out(reading, known, today),
                        awaited.season,
                        awaited.is_rest,
                        awaited.last_episode_on and awaited.last_episode_on.isoformat(),
                        _seasons(reading, known),
                    ),
                )
                cur.execute(
                    "DELETE FROM release_date WHERE media_type = ? AND tmdb_id = ? AND kind = ?",
                    (*title, ReleaseKind.EPISODE.value),
                )
                cur.execute(
                    "UPDATE release_date SET is_listed = 0 WHERE media_type = ? AND tmdb_id = ?",
                    title,
                )
                cur.executemany(
                    "INSERT OR REPLACE INTO release_date VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                    [
                        (
                            *title,
                            release.kind.value,
                            _NO_NUMBER if release.season is None else release.season,
                            _NO_NUMBER if release.episode is None else release.episode,
                            release.day.isoformat(),
                            release.day <= today,
                        )
                        for release in reading.releases
                    ],
                )
            self._notices.add_news(cur, news, detail)

    def forget(self, titles: Sequence[TitleKey]) -> None:
        """Titles nobody follows any more; following one again starts afresh."""
        with self._jobs.transaction() as cur:
            for table in ("release_reading", "release_date"):
                cur.executemany(
                    f"DELETE FROM {table} WHERE media_type = ? AND tmdb_id = ?",
                    [(media_type.value, tmdb_id) for media_type, tmdb_id in titles],
                )

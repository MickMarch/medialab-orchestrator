"""The release dates of everything followed, as last read from TMDB.

Lives in the job database and is written in one step with the messages the
reading leads to, so a change is told once. A date that TMDB no longer lists is
kept, unlisted: when it returns elsewhere it has moved, and is not new.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from medialab_contracts import MediaType, NoticeDetail, ReleaseKind, TitleEnding, WatchlistItem

from medialab_orchestrator.services.release_news import (
    KnownRelease,
    Release,
    ReleaseKey,
    ending_news,
    news_of,
)
from medialab_orchestrator.store.jobs import JobStore
from medialab_orchestrator.store.notices import NoticeStore

_NO_NUMBER = 0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS release_reading (
    media_type TEXT    NOT NULL,
    tmdb_id    INTEGER NOT NULL,
    read_at    TEXT    NOT NULL,
    read_on    TEXT    NOT NULL,
    ending     TEXT,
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
    PRIMARY KEY (media_type, tmdb_id, kind, season, episode)
);
"""

TitleKey = tuple[MediaType, int]


@dataclass(frozen=True)
class Reading:
    """What TMDB says about one followed title now."""

    item: WatchlistItem
    releases: Sequence[Release]
    ending: TitleEnding | None = None
    """Set for a show with nothing more to come."""


@dataclass(frozen=True)
class KnownTitle:
    read_at: datetime
    read_on: date
    """The day at home of the reading."""
    ending: TitleEnding | None
    releases: dict[ReleaseKey, KnownRelease]


class ReleaseStore:
    def __init__(self, jobs: JobStore, notices: NoticeStore) -> None:
        self._jobs = jobs
        self._notices = notices
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    def known(self) -> dict[TitleKey, KnownTitle]:
        with self._jobs.transaction() as cur:
            readings = cur.execute("SELECT * FROM release_reading").fetchall()
            dates = cur.execute("SELECT * FROM release_date").fetchall()
        titles = {
            (MediaType(row["media_type"]), row["tmdb_id"]): KnownTitle(
                read_at=datetime.fromisoformat(row["read_at"]),
                read_on=date.fromisoformat(row["read_on"]),
                ending=TitleEnding(row["ending"]) if row["ending"] else None,
                releases={},
            )
            for row in readings
        }
        for row in dates:
            release = KnownRelease(
                kind=ReleaseKind(row["kind"]),
                day=date.fromisoformat(row["day"]),
                season=row["season"] or None,
                episode=row["episode"] or None,
                is_listed=bool(row["is_listed"]),
            )
            titles[MediaType(row["media_type"]), row["tmdb_id"]].releases[release.key] = release
        return titles

    def record(self, readings: Sequence[Reading], *, today: date, detail: NoticeDetail) -> None:
        """Remember the readings and store the news in them, or do neither. The
        first reading of a title has no news."""
        before = self.known()
        now = datetime.now(UTC).isoformat(timespec="seconds")
        news = []
        with self._jobs.transaction() as cur:
            for reading in readings:
                item = reading.item
                title = (item.media_type.value, item.tmdb_id)
                known = before.get((item.media_type, item.tmdb_id))
                if known is not None:
                    news += news_of(
                        item, reading.releases, known.releases, read_on=known.read_on, today=today
                    )
                    news += ending_news(item, reading.ending, known.ending, today=today)
                cur.execute(
                    "INSERT OR REPLACE INTO release_reading VALUES (?, ?, ?, ?, ?)",
                    (
                        *title,
                        now,
                        today.isoformat(),
                        reading.ending.value if reading.ending else None,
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
                    "INSERT OR REPLACE INTO release_date VALUES (?, ?, ?, ?, ?, ?, 1)",
                    [
                        (
                            *title,
                            release.kind.value,
                            release.season or _NO_NUMBER,
                            release.episode or _NO_NUMBER,
                            release.day.isoformat(),
                        )
                        for release in reading.releases
                    ],
                )
            if news and detail is not NoticeDetail.OFF:
                self._notices.add_news(cur, news)

    def forget(self, titles: Sequence[TitleKey]) -> None:
        """Titles nobody follows any more; following one again starts afresh."""
        with self._jobs.transaction() as cur:
            for table in ("release_reading", "release_date"):
                cur.executemany(
                    f"DELETE FROM {table} WHERE media_type = ? AND tmdb_id = ?",
                    [(media_type.value, tmdb_id) for media_type, tmdb_id in titles],
                )

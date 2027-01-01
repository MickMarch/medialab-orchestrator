"""SQLite-backed watchlist store: one shared list of the shows and movies that
are downloaded automatically, plus the record of what each follow has already submitted.

Lives in the same database file as ``pipeline_job``. Title, year, poster and
overview are stored at add time so listing never calls TMDB. A title is added,
then followed, which sets ``kind = following`` and the columns of its kind; one
that was only added is followed, paused, at the next start. A
``follow_submission`` row per (show, season, episode) keeps a follow from
re-queueing an episode whose job was later deleted, failed or replaced.
"""

from __future__ import annotations

import builtins
import json
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NamedTuple

from medialab_contracts import (
    DEFAULT_FOLLOW_RESOLUTION,
    AddedBy,
    FollowLevel,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    FollowState,
    MediaType,
    MissReason,
    MovieAvailability,
    MovieFollowRequest,
    MovieFollowState,
    MovieQuality,
    NumberingMode,
    SeasonFollowMode,
    SeasonFollowState,
    SubmissionState,
    WatchlistAddRequest,
    WatchlistItem,
    WatchlistKind,
)

from medialab_orchestrator.core.logger import app_logger

_IN_MEMORY = ":memory:"

WATCHLIST_TABLE = "watchlist_item"
LEGACY_WATCHLIST_TABLE = "wishlist_item"
SUBMISSION_TABLE = "follow_submission"
SEASON_TABLE = "follow_season"
MISS_TABLE = "missed_copy"
# Held the Jellyfin in-app requests removed with the Discover libraries.
RETIRED_REQUEST_TABLE = "jellyfin_request"
# Request statuses that had filed no job or follow yet; these carry over as saved titles.
_UNFILED_REQUEST_STATUSES = ("requested", "not_found")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {WATCHLIST_TABLE} (
    tmdb_id           INTEGER NOT NULL,
    media_type        TEXT    NOT NULL,
    title             TEXT    NOT NULL,
    year              TEXT,
    poster_path       TEXT,
    overview          TEXT    NOT NULL DEFAULT '',
    added_at          TEXT    NOT NULL,
    kind              TEXT    NOT NULL DEFAULT '{WatchlistKind.SAVED.value}',
    follow_mode       TEXT,
    follow_season     INTEGER,
    follow_episode    INTEGER,
    follow_resolution TEXT,
    follow_numbering  TEXT,
    follow_episode_group TEXT,
    follow_prefer_multi_audio INTEGER NOT NULL DEFAULT 0,
    follow_seasons    TEXT,
    follow_new_episodes INTEGER NOT NULL DEFAULT 1,
    follow_paused     INTEGER NOT NULL DEFAULT 0,
    followed_at       TEXT,
    last_checked_at   TEXT,
    last_submitted    TEXT,
    follow_looking_for TEXT,
    follow_asked      TEXT,
    movie_quality     TEXT,
    movie_job_id      TEXT,
    movie_cam_job_id  TEXT,
    movie_cinema_date TEXT,
    movie_home_date   TEXT,
    added_by          TEXT,
    is_rest_allowed   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (media_type, tmdb_id)
);
CREATE TABLE IF NOT EXISTS {SUBMISSION_TABLE} (
    tmdb_id      INTEGER NOT NULL,
    season       INTEGER NOT NULL,
    episode      INTEGER NOT NULL,
    job_id       TEXT,
    state        TEXT    NOT NULL,
    submitted_at TEXT    NOT NULL,
    PRIMARY KEY (tmdb_id, season, episode)
);
CREATE TABLE IF NOT EXISTS {SEASON_TABLE} (
    tmdb_id       INTEGER NOT NULL,
    season        INTEGER NOT NULL,
    mode          TEXT    NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_tried_at TEXT,
    job_id        TEXT,
    PRIMARY KEY (tmdb_id, season)
);
CREATE TABLE IF NOT EXISTS {MISS_TABLE} (
    media_type  TEXT    NOT NULL,
    tmdb_id     INTEGER NOT NULL,
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,
    reason      TEXT    NOT NULL,
    searched_at TEXT    NOT NULL,
    PRIMARY KEY (media_type, tmdb_id, season, episode)
);
"""

# Columns added to the pre-watchlist table. Applied with ALTER TABLE at
# startup when an existing database lacks them (SQLite, no migration tool).
_ADDED_COLUMNS: dict[str, str] = {
    "kind": f"TEXT NOT NULL DEFAULT '{WatchlistKind.SAVED.value}'",
    "follow_mode": "TEXT",
    "follow_season": "INTEGER",
    "follow_episode": "INTEGER",
    "follow_resolution": "TEXT",
    "follow_numbering": "TEXT",
    "follow_episode_group": "TEXT",
    "follow_prefer_multi_audio": "INTEGER NOT NULL DEFAULT 0",
    "follow_seasons": "TEXT",
    "follow_new_episodes": "INTEGER NOT NULL DEFAULT 1",
    "follow_paused": "INTEGER NOT NULL DEFAULT 0",
    "followed_at": "TEXT",
    "last_checked_at": "TEXT",
    "last_submitted": "TEXT",
    "follow_looking_for": "TEXT",
    "follow_asked": "TEXT",
    "movie_quality": "TEXT",
    "movie_job_id": "TEXT",
    "movie_cam_job_id": "TEXT",
    "movie_cinema_date": "TEXT",
    "movie_home_date": "TEXT",
    "added_by": "TEXT",
    "is_rest_allowed": "INTEGER NOT NULL DEFAULT 0",
}

_NUMBERING_COLUMN = "follow_numbering"

# Re-adding refreshes the stored metadata but keeps the original added_at and
# the follow state, so a repeat add from a second UI neither reorders the list
# nor drops a follow.
_UPSERT = f"""
INSERT INTO {WATCHLIST_TABLE}
    (tmdb_id, media_type, title, year, poster_path, overview, added_at, added_by)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (media_type, tmdb_id) DO UPDATE SET
    title = excluded.title,
    year = excluded.year,
    poster_path = excluded.poster_path,
    overview = excluded.overview
"""

_SELECT_ITEM = f"SELECT * FROM {WATCHLIST_TABLE} WHERE media_type = ? AND tmdb_id = ?"

# Changing the options of a followed show keeps its level.
_FOLLOW = f"""
UPDATE {WATCHLIST_TABLE} SET
    follow_paused = COALESCE(:paused, CASE WHEN kind = :kind THEN follow_paused ELSE 0 END),
    followed_at = :followed_at,
    kind = :kind, follow_mode = :mode, follow_season = :season, follow_episode = :episode,
    follow_resolution = :resolution, follow_numbering = :numbering,
    follow_episode_group = :episode_group, follow_prefer_multi_audio = :multi_audio,
    follow_seasons = :seasons, follow_new_episodes = :new_episodes
WHERE media_type = :media_type AND tmdb_id = :tmdb_id
"""

# Changing the options of a listed movie checks it again soon, but keeps its
# jobs, and its level unless one is given.
_FOLLOW_MOVIE = f"""
UPDATE {WATCHLIST_TABLE} SET
    follow_paused = COALESCE(?, CASE WHEN kind = ? THEN follow_paused ELSE 0 END),
    kind = ?, movie_quality = ?, follow_resolution = ?,
    followed_at = COALESCE(followed_at, ?), last_checked_at = NULL
WHERE media_type = ? AND tmdb_id = ?
"""

# There are no bookmarks: what was only saved waits, paused, for the user.
_FOLLOW_SAVED_MOVIES = f"""
UPDATE {WATCHLIST_TABLE} SET
    kind = ?, movie_quality = ?, follow_resolution = ?, follow_paused = 1, followed_at = ?
WHERE media_type = ? AND kind = ?
"""
_FOLLOW_SAVED_SHOWS = f"""
UPDATE {WATCHLIST_TABLE} SET
    kind = ?, follow_mode = ?, follow_resolution = ?, follow_paused = 1, followed_at = ?
WHERE media_type = ? AND kind = ?
"""

_RECORD_SUBMISSION = f"""
INSERT INTO {SUBMISSION_TABLE} (tmdb_id, season, episode, job_id, state, submitted_at)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (tmdb_id, season, episode) DO UPDATE SET
    job_id = excluded.job_id,
    state = excluded.state,
    submitted_at = excluded.submitted_at
"""

# A tried attempt adds one and stamps the time; a plain decision changes only
# the mode. A job id, once known, is kept until the row is cleared.
_SET_SEASON_MODE = f"""
INSERT INTO {SEASON_TABLE} (tmdb_id, season, mode, attempts, last_tried_at, job_id)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (tmdb_id, season) DO UPDATE SET
    mode = excluded.mode,
    attempts = attempts + excluded.attempts,
    last_tried_at = COALESCE(excluded.last_tried_at, last_tried_at),
    job_id = COALESCE(excluded.job_id, job_id)
"""
_SELECT_SEASON = f"SELECT * FROM {SEASON_TABLE} WHERE tmdb_id = ? AND season = ?"

# rowid breaks ties between adds within the same second.
_NEWEST_FIRST = " ORDER BY added_at DESC, rowid DESC"

EpisodeKeyTuple = tuple[int, int]
WHOLE_TITLE: EpisodeKeyTuple = (0, 0)
"""Stands for a movie where an episode is asked for."""
SubmissionRecord = tuple[SubmissionState, str | None]


@dataclass(frozen=True)
class MovieJobs:
    """The jobs of a listed movie: the one that counts now, and the finished
    cinema recording that its home release will replace."""

    job_id: str | None = None
    cam_job_id: str | None = None


class WantedEpisode(NamedTuple):
    season: int
    episode: int
    pack_season: int
    """The season a pack of it is named by."""


class LookingFor(NamedTuple):
    since: datetime
    """When the show was read."""
    episodes: list[WantedEpisode]
    asked: list[WantedEpisode] | None = None
    """Every episode that was asked for and is out, those included. ``None`` when it
    was read before this was kept."""
    ready: list[EpisodeKeyTuple] = []  # noqa: RUF012
    """Those of them that were in the library."""


class Miss(NamedTuple):
    reason: MissReason
    searched_at: datetime


class WatchlistMark(NamedTuple):
    kind: WatchlistKind
    level: FollowLevel | None
    """``None`` for a title that is not followed yet."""


class WatchlistItemNotFoundError(Exception):
    """Raised when a follow operation targets a title that is not on the list."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _paused(level: FollowLevel | None) -> int | None:
    """The pause column holds the level; ``None`` leaves it."""
    return None if level is None else int(level is FollowLevel.UPDATES)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


class WatchlistStore:
    """Synchronous SQLite watchlist store, same connection and locking pattern
    as ``JobStore``: per-operation connections for a file, one shared
    connection for ``:memory:``."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        if db_path != _IN_MEMORY:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._shared: sqlite3.Connection | None = self._connect() if db_path == _IN_MEMORY else None
        with self._cursor() as cur:
            _migrate(cur)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        conn = self._shared or self._connect()
        self._lock.acquire()
        try:
            cur = conn.cursor()
            yield cur
            conn.commit()
        finally:
            self._lock.release()
            if self._shared is None:
                conn.close()

    # The list

    def add(
        self,
        media_type: MediaType,
        tmdb_id: int,
        request: WatchlistAddRequest,
        *,
        added_by: str | None = None,
    ) -> WatchlistItem:
        """Idempotent upsert; returns the stored row. A repeat keeps ``added_at``,
        whoever was first, and any follow state."""
        with self._cursor() as cur:
            cur.execute(
                _UPSERT,
                (
                    tmdb_id,
                    media_type.value,
                    request.title,
                    request.year,
                    request.poster_path,
                    request.overview,
                    _now(),
                    added_by,
                ),
            )
            row = cur.execute(_SELECT_ITEM, (media_type.value, tmdb_id)).fetchone()
        return _row_to_item(row)

    def get(self, media_type: MediaType, tmdb_id: int) -> WatchlistItem | None:
        with self._cursor() as cur:
            row = cur.execute(_SELECT_ITEM, (media_type.value, tmdb_id)).fetchone()
        return _row_to_item(row) if row is not None else None

    def remove(self, media_type: MediaType, tmdb_id: int) -> None:
        """Delete the row whatever its kind, and a show's season states; absent is a no-op."""
        with self._cursor() as cur:
            cur.execute(
                f"DELETE FROM {WATCHLIST_TABLE} WHERE media_type = ? AND tmdb_id = ?",
                (media_type.value, tmdb_id),
            )
            _forget_misses(cur, media_type, tmdb_id)
            if media_type is MediaType.SHOW:
                cur.execute(f"DELETE FROM {SEASON_TABLE} WHERE tmdb_id = ?", (tmdb_id,))

    def list(
        self, media_type: MediaType | None = None, kind: WatchlistKind | None = None
    ) -> builtins.list[WatchlistItem]:
        """All items, newest first, optionally filtered by media type and kind."""
        clauses: builtins.list[str] = []
        params: builtins.list[str] = []
        if media_type is not None:
            clauses.append("media_type = ?")
            params.append(media_type.value)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind.value)
        query = f"SELECT * FROM {WATCHLIST_TABLE}"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with self._cursor() as cur:
            rows = cur.execute(query + _NEWEST_FIRST, tuple(params)).fetchall()
        return [_row_to_item(row) for row in rows]

    def marks(self, media_type: MediaType) -> dict[int, WatchlistMark]:
        """The TMDB ids on the list for one media type, each with how it is there."""
        with self._cursor() as cur:
            rows = cur.execute(
                f"SELECT tmdb_id, kind, follow_paused FROM {WATCHLIST_TABLE} WHERE media_type = ?",
                (media_type.value,),
            ).fetchall()
        return {
            row["tmdb_id"]: WatchlistMark(
                WatchlistKind(row["kind"]),
                FollowLevel.of(bool(row["follow_paused"]))
                if row["kind"] == WatchlistKind.FOLLOWING.value
                else None,
            )
            for row in rows
        }

    def claim(self, media_type: MediaType, tmdb_id: int, owner_id: str) -> None:
        """The title is this person's from now on, within their limits."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET added_by = ?, is_rest_allowed = 0 "
                "WHERE media_type = ? AND tmdb_id = ?",
                (owner_id, media_type.value, tmdb_id),
            )

    def change_owner(self, before: str, after: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET added_by = ? WHERE added_by = ?", (after, before)
            )

    def allow_rest(self, media_type: MediaType, tmdb_id: int) -> None:
        """An admin lets this title pass the limits."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET is_rest_allowed = 1 "
                "WHERE media_type = ? AND tmdb_id = ?",
                (media_type.value, tmdb_id),
            )
            if media_type is MediaType.MOVIE:
                self._check_again(cur, tmdb_id)

    def is_rest_allowed(self, media_type: MediaType, tmdb_id: int) -> bool:
        with self._cursor() as cur:
            row = cur.execute(_SELECT_ITEM, (media_type.value, tmdb_id)).fetchone()
        return row is not None and bool(row["is_rest_allowed"])

    # Shows

    def follow(
        self, tmdb_id: int, request: FollowRequest, *, running_jobs: Collection[str] = ()
    ) -> WatchlistItem:
        """Turn the saved show into a follow: stores the start, resolution,
        numbering and audio preference. For a show that is followed already it
        changes the options: a paused one stays paused. The row must exist. A
        changed numbering clears the show's season states, whose season numbers
        then mean other episodes. What was deleted or fetched before and is now
        chosen anew is wanted again, unless one of ``running_jobs`` brings it."""
        with self._cursor() as cur:
            previous = cur.execute(_SELECT_ITEM, (MediaType.SHOW.value, tmdb_id)).fetchone()
            if previous is not None and (
                previous["follow_numbering"] or NumberingMode.AUTO.value,
                previous["follow_episode_group"],
            ) != (request.numbering.value, request.episode_group_id):
                cur.execute(f"DELETE FROM {SEASON_TABLE} WHERE tmdb_id = ?", (tmdb_id,))
            before = _row_to_follow(previous) if previous is not None else None
            _forget_misses(cur, MediaType.SHOW, tmdb_id)
            cur.execute(
                _FOLLOW,
                {
                    "paused": _paused(request.level),
                    "kind": WatchlistKind.FOLLOWING.value,
                    "mode": request.start.mode.value,
                    "season": request.start.season,
                    "episode": request.start.episode,
                    "resolution": request.resolution,
                    "numbering": request.numbering.value,
                    "episode_group": request.episode_group_id,
                    "multi_audio": int(request.prefer_multi_audio),
                    "seasons": json.dumps(request.start.seasons) if request.start.seasons else None,
                    "new_episodes": int(request.new_episodes),
                    "followed_at": _follow_day(before, request),
                    "media_type": MediaType.SHOW.value,
                    "tmdb_id": tmdb_id,
                },
            )
            row = _require_row(cur, tmdb_id, MediaType.SHOW)
            self._want_again(cur, tmdb_id, before, request.start, running_jobs)
        return _row_to_item(row)

    @staticmethod
    def _want_again(
        cur: sqlite3.Cursor,
        tmdb_id: int,
        before: FollowState | None,
        start: FollowStart,
        running_jobs: Collection[str],
    ) -> None:
        """Forget what became of the episodes this start names and the one
        before did not: naming them asks for them."""
        rows = cur.execute(
            f"SELECT season, episode, job_id FROM {SUBMISSION_TABLE} WHERE tmdb_id = ?", (tmdb_id,)
        ).fetchall()
        cur.executemany(
            f"DELETE FROM {SUBMISSION_TABLE} WHERE tmdb_id = ? AND season = ? AND episode = ?",
            [
                (tmdb_id, row["season"], row["episode"])
                for row in rows
                if _names(start, row["season"], row["episode"])
                and not (before and _names(before.start, row["season"], row["episode"]))
                and row["job_id"] not in running_jobs
            ],
        )

    def set_paused(self, media_type: MediaType, tmdb_id: int, paused: bool) -> WatchlistItem:
        """Pause or resume; the title must be on the list. A resumed movie is
        checked again soon."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET follow_paused = ? "
                "WHERE media_type = ? AND tmdb_id = ? AND kind = ?",
                (int(paused), media_type.value, tmdb_id, WatchlistKind.FOLLOWING.value),
            )
            if media_type is MediaType.MOVIE and not paused:
                self._check_again(cur, tmdb_id)
            row = _require_row(cur, tmdb_id, media_type, kind=WatchlistKind.FOLLOWING)
        return _row_to_item(row)

    # Movies

    def follow_movie(self, tmdb_id: int, request: MovieFollowRequest) -> WatchlistItem:
        """Download the movie automatically with these options; the row must exist."""
        with self._cursor() as cur:
            _forget_misses(cur, MediaType.MOVIE, tmdb_id)
            cur.execute(
                _FOLLOW_MOVIE,
                (
                    _paused(request.level),
                    WatchlistKind.FOLLOWING.value,
                    WatchlistKind.FOLLOWING.value,
                    request.quality.value,
                    request.resolution,
                    _now(),
                    MediaType.MOVIE.value,
                    tmdb_id,
                ),
            )
            row = _require_row(cur, tmdb_id, MediaType.MOVIE)
        return _row_to_item(row)

    def resume_movies(self) -> int:
        """Start every paused movie; how many there were."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET follow_paused = 0, last_checked_at = NULL "
                "WHERE media_type = ? AND kind = ? AND follow_paused = 1",
                (MediaType.MOVIE.value, WatchlistKind.FOLLOWING.value),
            )
            return cur.rowcount

    def movie_jobs(self, tmdb_id: int) -> MovieJobs:
        with self._cursor() as cur:
            row = cur.execute(_SELECT_ITEM, (MediaType.MOVIE.value, tmdb_id)).fetchone()
        return MovieJobs(row["movie_job_id"], row["movie_cam_job_id"]) if row else MovieJobs()

    def set_movie_jobs(self, tmdb_id: int, jobs: MovieJobs) -> None:
        """Absent is a no-op: not every download is of a listed movie."""
        with self._cursor() as cur:
            _forget_misses(cur, MediaType.MOVIE, tmdb_id)
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET movie_job_id = ?, movie_cam_job_id = ? "
                "WHERE media_type = ? AND tmdb_id = ?",
                (jobs.job_id, jobs.cam_job_id, MediaType.MOVIE.value, tmdb_id),
            )

    def retry_movie(self, tmdb_id: int, *, cam_job_id: str | None = None) -> WatchlistItem:
        """Forget what was downloaded before, except this recording, and look again."""
        with self._cursor() as cur:
            _require_row(cur, tmdb_id, MediaType.MOVIE, kind=WatchlistKind.FOLLOWING)
            _forget_misses(cur, MediaType.MOVIE, tmdb_id)
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET movie_job_id = NULL, movie_cam_job_id = ? "
                "WHERE media_type = ? AND tmdb_id = ?",
                (cam_job_id, MediaType.MOVIE.value, tmdb_id),
            )
            self._check_again(cur, tmdb_id)
            row = _require_row(cur, tmdb_id, MediaType.MOVIE)
        return _row_to_item(row)

    @staticmethod
    def _check_again(cur: sqlite3.Cursor, tmdb_id: int) -> None:
        cur.execute(
            f"UPDATE {WATCHLIST_TABLE} SET last_checked_at = NULL "
            "WHERE media_type = ? AND tmdb_id = ?",
            (MediaType.MOVIE.value, tmdb_id),
        )

    def mark_movie_checked(
        self, tmdb_id: int, when: datetime, availability: MovieAvailability
    ) -> None:
        def text(day: date | None) -> str | None:
            return day.isoformat() if day else None

        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET last_checked_at = ?, movie_cinema_date = ?, "
                "movie_home_date = ? WHERE media_type = ? AND tmdb_id = ?",
                (
                    _timestamp(when),
                    text(availability.cinema_date),
                    text(availability.home_date),
                    MediaType.MOVIE.value,
                    tmdb_id,
                ),
            )

    def set_looking_for(self, tmdb_id: int, looking_for: LookingFor) -> None:
        since, episodes, asked, ready = looking_for
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET follow_looking_for = ?, follow_asked = ? "
                "WHERE media_type = ? AND tmdb_id = ?",
                (
                    json.dumps([_timestamp(since), episodes]),
                    # By itself: an older version reads the other column.
                    None if asked is None else json.dumps([asked, ready]),
                    MediaType.SHOW.value,
                    tmdb_id,
                ),
            )

    def record_miss(
        self,
        media_type: MediaType,
        tmdb_id: int,
        reason: MissReason,
        episode: EpisodeKeyTuple = WHOLE_TITLE,
    ) -> None:
        """Keep why the last search took no copy, of a title that is still listed:
        a search takes minutes."""
        with self._cursor() as cur:
            cur.execute(
                f"INSERT OR REPLACE INTO {MISS_TABLE} "
                f"SELECT media_type, tmdb_id, ?, ?, ?, ? FROM {WATCHLIST_TABLE} "
                "WHERE media_type = ? AND tmdb_id = ?",
                (*episode, reason.value, _now(), media_type.value, tmdb_id),
            )

    def forget_miss(
        self, media_type: MediaType, tmdb_id: int, episode: EpisodeKeyTuple = WHOLE_TITLE
    ) -> None:
        """A copy was found, whether or not it may be downloaded."""
        with self._cursor() as cur:
            _forget_misses(cur, media_type, tmdb_id, episode)

    def misses(self) -> dict[tuple[MediaType, int], dict[EpisodeKeyTuple, Miss]]:
        """Why the last search for each took no copy."""
        with self._cursor() as cur:
            rows = cur.execute(f"SELECT * FROM {MISS_TABLE}").fetchall()
        found: dict[tuple[MediaType, int], dict[EpisodeKeyTuple, Miss]] = {}
        for row in rows:
            of_title = found.setdefault((MediaType(row["media_type"]), row["tmdb_id"]), {})
            of_title[row["season"], row["episode"]] = Miss(
                MissReason(row["reason"]), datetime.fromisoformat(row["searched_at"])
            )
        return found

    def looking_for(self) -> dict[int, LookingFor | None]:
        """What each show wanted when it was last read; ``None`` before the
        first time. A show that is only followed for news is left out."""
        with self._cursor() as cur:
            rows = cur.execute(
                f"SELECT tmdb_id, follow_looking_for, follow_asked FROM {WATCHLIST_TABLE} "
                "WHERE media_type = ? AND kind = ? AND NOT follow_paused",
                (MediaType.SHOW.value, WatchlistKind.FOLLOWING.value),
            ).fetchall()
            given_up: defaultdict[int, set[EpisodeKeyTuple]] = defaultdict(set)
            for row in cur.execute(
                f"SELECT tmdb_id, season, episode FROM {SUBMISSION_TABLE} WHERE state = ?",
                (SubmissionState.IGNORED.value,),
            ):
                given_up[row["tmdb_id"]].add((row["season"], row["episode"]))
        return {
            row["tmdb_id"]: None
            if row["follow_looking_for"] is None
            else _to_looking_for(
                row["follow_looking_for"], row["follow_asked"], given_up[row["tmdb_id"]]
            )
            for row in rows
        }

    def mark_checked(self, tmdb_id: int, when: datetime, last_submitted: str | None = None) -> None:
        """Stamp the follow's last check, and its last submitted episode when given."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET last_checked_at = ? "
                "WHERE media_type = ? AND tmdb_id = ?",
                (_timestamp(when), MediaType.SHOW.value, tmdb_id),
            )
            if last_submitted is not None:
                cur.execute(
                    f"UPDATE {WATCHLIST_TABLE} SET last_submitted = ? "
                    "WHERE media_type = ? AND tmdb_id = ?",
                    (last_submitted, MediaType.SHOW.value, tmdb_id),
                )

    # Season states (season packs)

    def season_states(self, tmdb_id: int) -> dict[int, SeasonFollowState]:
        """The seasons of a follow that have a recorded mode, by season number."""
        with self._cursor() as cur:
            rows = cur.execute(
                f"SELECT * FROM {SEASON_TABLE} WHERE tmdb_id = ? ORDER BY season", (tmdb_id,)
            ).fetchall()
        return {row["season"]: _row_to_season(row) for row in rows}

    def season_state(self, tmdb_id: int, season: int) -> SeasonFollowState | None:
        with self._cursor() as cur:
            row = cur.execute(_SELECT_SEASON, (tmdb_id, season)).fetchone()
        return _row_to_season(row) if row is not None else None

    def set_season_mode(
        self,
        tmdb_id: int,
        season: int,
        mode: SeasonFollowMode,
        *,
        tried: bool = False,
        job_id: str | None = None,
    ) -> SeasonFollowState:
        """Record the season's mode. ``tried`` counts one pack attempt and stamps
        it; ``job_id`` records the pack job once submitted."""
        with self._cursor() as cur:
            cur.execute(
                _SET_SEASON_MODE,
                (tmdb_id, season, mode.value, int(tried), _now() if tried else None, job_id),
            )
            row = cur.execute(_SELECT_SEASON, (tmdb_id, season)).fetchone()
        return _row_to_season(row)

    # Submissions

    def submissions(self, tmdb_id: int) -> dict[EpisodeKeyTuple, SubmissionRecord]:
        """What the follow has submitted, by (season, episode): state and job id."""
        with self._cursor() as cur:
            rows = cur.execute(
                f"SELECT season, episode, state, job_id FROM {SUBMISSION_TABLE} WHERE tmdb_id = ?",
                (tmdb_id,),
            ).fetchall()
        return {
            (row["season"], row["episode"]): (SubmissionState(row["state"]), row["job_id"])
            for row in rows
        }

    def record_submission(self, tmdb_id: int, season: int, episode: int, job_id: str) -> None:
        """Mark the episode submitted by ``job_id`` now; a repeat overwrites."""
        with self._cursor() as cur:
            cur.execute(
                _RECORD_SUBMISSION,
                (tmdb_id, season, episode, job_id, SubmissionState.SUBMITTED.value, _now()),
            )
            _forget_misses(cur, MediaType.SHOW, tmdb_id, (season, episode))

    def ignore_episodes(self, tmdb_id: int, episodes: Iterable[EpisodeKeyTuple]) -> None:
        """Episodes deleted from the library stay off the wanted list."""
        with self._cursor() as cur:
            cur.executemany(
                _RECORD_SUBMISSION,
                [(tmdb_id, s, e, None, SubmissionState.IGNORED.value, _now()) for s, e in episodes],
            )

    def ignore_submission_for_job(self, job_id: str) -> None:
        """A job deleted through medialab keeps its episode off the wanted list."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {SUBMISSION_TABLE} SET state = ? WHERE job_id = ?",
                (SubmissionState.IGNORED.value, job_id),
            )

    def clear_submissions_of_job(self, tmdb_id: int, job_id: str) -> bool:
        """Look for everything again that ``job_id`` was to bring. ``False`` when
        the follow did not submit it."""
        with self._cursor() as cur:
            cur.execute(
                f"DELETE FROM {SUBMISSION_TABLE} WHERE tmdb_id = ? AND job_id = ?",
                (tmdb_id, job_id),
            )
            return cur.rowcount > 0

    def repoint_submission(
        self, old_job_id: str, new_job_id: str, *, is_capture: bool = False
    ) -> None:
        """A redo moves the submission to the replacement job, which for a movie is a
        cinema recording only when that is said."""
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE {SUBMISSION_TABLE} SET job_id = ? WHERE job_id = ?",
                (new_job_id, old_job_id),
            )
            cur.execute(
                f"UPDATE {WATCHLIST_TABLE} SET movie_job_id = ?, "
                "movie_cam_job_id = "
                "CASE WHEN movie_cam_job_id = ? THEN ? ELSE movie_cam_job_id END "
                "WHERE movie_job_id = ? OR movie_cam_job_id = ?",
                (
                    new_job_id,
                    old_job_id,
                    new_job_id if is_capture else None,
                    old_job_id,
                    old_job_id,
                ),
            )

    def clear_submission(self, tmdb_id: int, season: int, episode: int) -> None:
        """Forget the submission so the next follow check may fetch the episode again."""
        with self._cursor() as cur:
            cur.execute(
                f"DELETE FROM {SUBMISSION_TABLE} WHERE tmdb_id = ? AND season = ? AND episode = ?",
                (tmdb_id, season, episode),
            )


def _forget_misses(
    cur: sqlite3.Cursor,
    media_type: MediaType,
    tmdb_id: int,
    episode: EpisodeKeyTuple | None = None,
) -> None:
    """Of one episode, or all of the title."""
    season, number = episode or (None, None)
    cur.execute(
        f"DELETE FROM {MISS_TABLE} WHERE media_type = ? AND tmdb_id = ?"
        " AND season = COALESCE(?, season) AND episode = COALESCE(?, episode)",
        (media_type.value, tmdb_id, season, number),
    )


def _migrate(cur: sqlite3.Cursor) -> None:
    """Rename the pre-watchlist table when only it exists, create what is
    missing, add the follow columns an older table lacks, then retire the
    request table."""
    tables = {
        row["name"] for row in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if LEGACY_WATCHLIST_TABLE in tables and WATCHLIST_TABLE not in tables:
        cur.execute(f"ALTER TABLE {LEGACY_WATCHLIST_TABLE} RENAME TO {WATCHLIST_TABLE}")
    cur.executescript(_SCHEMA)
    present = {row["name"] for row in cur.execute(f"PRAGMA table_info({WATCHLIST_TABLE})")}
    for column, definition in _ADDED_COLUMNS.items():
        if column not in present:
            cur.execute(f"ALTER TABLE {WATCHLIST_TABLE} ADD COLUMN {column} {definition}")
    if present and _NUMBERING_COLUMN not in present:
        # Season rows written before numbering existed are TMDB seasons; under
        # auto numbering they may now mean release seasons. Cleared once: a
        # parked pack is simply tried again.
        cur.execute(f"DELETE FROM {SEASON_TABLE}")
    if RETIRED_REQUEST_TABLE in tables:
        _carry_over_requests(cur)
        cur.execute(f"DROP TABLE {RETIRED_REQUEST_TABLE}")
    _follow_saved(cur)
    # Such a season used to wait for a person; now it goes by episode by itself.
    cur.execute(
        f"UPDATE {SEASON_TABLE} SET mode = ? WHERE mode = ?",
        (SeasonFollowMode.EPISODES.value, SeasonFollowMode.PACK_NOT_FOUND.value),
    )


def _follow_saved(cur: sqlite3.Cursor) -> None:
    """Turn every title that was only saved into a paused automatic download:
    movies with the default options, shows for new episodes."""
    following, saved = WatchlistKind.FOLLOWING.value, WatchlistKind.SAVED.value
    common = (DEFAULT_FOLLOW_RESOLUTION, _now())
    options = MovieFollowRequest()
    for statement, media_type, first in (
        (_FOLLOW_SAVED_MOVIES, MediaType.MOVIE, options.quality.value),
        (_FOLLOW_SAVED_SHOWS, MediaType.SHOW, FollowStartMode.NEW_ONLY.value),
    ):
        cur.execute(statement, (following, first, *common, media_type.value, saved))
        if cur.rowcount:
            app_logger.info(
                "%d saved %s(s) now wait, paused, for automatic download.",
                cur.rowcount,
                media_type.value,
            )


def _carry_over_requests(cur: sqlite3.Cursor) -> None:
    """Save each open request that filed nothing yet; a title already on the
    watchlist is left as it is. Shows are saved, not followed."""
    placeholders = ", ".join("?" for _ in _UNFILED_REQUEST_STATUSES)
    rows = cur.execute(
        f"SELECT media_type, tmdb_id, title, year FROM {RETIRED_REQUEST_TABLE} "
        f"WHERE status IN ({placeholders})",
        _UNFILED_REQUEST_STATUSES,
    ).fetchall()
    for row in rows:
        year = None if row["year"] is None else str(row["year"])
        cur.execute(
            f"INSERT INTO {WATCHLIST_TABLE} (tmdb_id, media_type, title, year, added_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (media_type, tmdb_id) DO NOTHING",
            (row["tmdb_id"], row["media_type"], row["title"], year, _now()),
        )
        if cur.rowcount:
            app_logger.info(
                "Retired Jellyfin request saved to the watchlist: %s %s (%s).",
                row["media_type"],
                row["tmdb_id"],
                row["title"],
            )


def _require_row(
    cur: sqlite3.Cursor,
    tmdb_id: int,
    media_type: MediaType,
    *,
    kind: WatchlistKind | None = None,
) -> sqlite3.Row:
    row = cur.execute(_SELECT_ITEM, (media_type.value, tmdb_id)).fetchone()
    if row is None or (kind is not None and row["kind"] != kind.value):
        what = "followed" if kind is WatchlistKind.FOLLOWING else "on the watchlist"
        raise WatchlistItemNotFoundError(f"{media_type.value.title()} {tmdb_id} is not {what}.")
    return row


def _names(start: FollowStart, season: int, episode: int) -> bool:
    """Whether the start asks for this episode itself, not only as a new one."""
    if start.mode is FollowStartMode.FROM:
        assert start.season is not None and start.episode is not None
        return (season, episode) >= (start.season, start.episode)
    return start.mode is FollowStartMode.BEGINNING or season in start.seasons


def _follow_day(before: FollowState | None, request: FollowRequest) -> str:
    """The day from which an episode counts as new. Other options keep it, so
    that nothing aired in between is skipped; "from now on" and "what is out
    now" start today when they are chosen, and so does a show that was on the
    list for news only."""
    is_kept = (
        before is not None
        and not (before.paused and request.level is FollowLevel.DOWNLOAD)
        and before.new_episodes == request.new_episodes
        and (
            before.start == request.start
            or (request.new_episodes and request.start.mode is not FollowStartMode.NEW_ONLY)
        )
    )
    return _timestamp(before.followed_at) if before is not None and is_kept else _now()


def _optional_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_to_follow(row: sqlite3.Row) -> FollowState | None:
    if (row["kind"], row["media_type"]) != (WatchlistKind.FOLLOWING.value, MediaType.SHOW.value):
        return None
    return FollowState(
        start=FollowStart(
            mode=FollowStartMode(row["follow_mode"]),
            season=row["follow_season"],
            episode=row["follow_episode"],
            seasons=json.loads(row["follow_seasons"] or "[]"),
        ),
        new_episodes=bool(row["follow_new_episodes"]),
        resolution=row["follow_resolution"],
        numbering=NumberingMode(row["follow_numbering"] or NumberingMode.AUTO.value),
        episode_group_id=row["follow_episode_group"],
        prefer_multi_audio=bool(row["follow_prefer_multi_audio"]),
        paused=bool(row["follow_paused"]),
        followed_at=datetime.fromisoformat(row["followed_at"]),
        last_checked_at=_optional_timestamp(row["last_checked_at"]),
        last_submitted=row["last_submitted"],
    )


def _row_to_movie(row: sqlite3.Row) -> MovieFollowState | None:
    """Without its stage, which depends on the jobs and the date."""
    if (row["kind"], row["media_type"]) != (WatchlistKind.FOLLOWING.value, MediaType.MOVIE.value):
        return None
    return MovieFollowState(
        quality=MovieQuality(row["movie_quality"]),
        resolution=row["follow_resolution"],
        paused=bool(row["follow_paused"]),
        followed_at=datetime.fromisoformat(row["followed_at"]),
        last_checked_at=_optional_timestamp(row["last_checked_at"]),
        availability=MovieAvailability(
            cinema_date=row["movie_cinema_date"], home_date=row["movie_home_date"]
        ),
    )


def _to_looking_for(
    stored: str, stored_asked: str | None, given_up: set[EpisodeKeyTuple]
) -> LookingFor:
    """Without what was given up or deleted since it was read."""
    since, episodes = json.loads(stored)
    asked, ready = json.loads(stored_asked) if stored_asked else (None, [])
    there = [(season, episode) for season, episode in ready]
    dropped = given_up.difference(there)

    def still(stored_episodes: list[list[int]]) -> list[WantedEpisode]:
        found = [WantedEpisode(*e) for e in stored_episodes]
        return [e for e in found if (e.season, e.episode) not in dropped]

    return LookingFor(
        datetime.fromisoformat(since),
        still(episodes),
        None if asked is None else still(asked),
        there,
    )


def _row_to_season(row: sqlite3.Row) -> SeasonFollowState:
    return SeasonFollowState(
        season=row["season"],
        mode=SeasonFollowMode(row["mode"]),
        attempts=row["attempts"],
        last_tried_at=_optional_timestamp(row["last_tried_at"]),
        job_id=row["job_id"],
    )


def _row_to_item(row: sqlite3.Row) -> WatchlistItem:
    return WatchlistItem(
        tmdb_id=row["tmdb_id"],
        media_type=MediaType(row["media_type"]),
        kind=WatchlistKind(row["kind"]),
        title=row["title"],
        year=row["year"],
        poster_path=row["poster_path"],
        overview=row["overview"],
        added_at=datetime.fromisoformat(row["added_at"]),
        follow=_row_to_follow(row),
        movie=_row_to_movie(row),
        # The name belongs to the household, which fills it in.
        added_by=AddedBy(id=row["added_by"], name="") if row["added_by"] else None,
    )

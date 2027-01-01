"""Media-ready messages and their delivery, one row per person and message.

The tables live in the job database and are written through ``JobStore``'s
transaction, so a job cannot finish without its message being stored.

A message collects lines until the bot is handed it, so downloads that finish
close together, or while the bot is away, arrive as one. A message that Discord
could not take is reopened and keeps collecting. The episodes of a season have a
message of their own, which is reopened when another one comes in soon after: it is
sent again with all of them, and the bot deletes the earlier one. Discord ignores a quick repeat
of a nonce, which must drop a duplicate but never a message with something new
in it, so the nonce changes with every added line, even when the wording (always
the same at ``discreet``) does not.
"""

import sqlite3
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from enum import Enum
from functools import partial
from typing import NamedTuple

from medialab_contracts import (
    DISCORD_CALLER_PREFIX,
    BotPersonState,
    NoticeDetail,
    NoticeOutcome,
    NoticeResult,
    NoticeState,
    NoticeView,
    NotificationKind,
    PendingNotice,
    PersonState,
    Role,
)

from medialab_orchestrator.services.notify import (
    MESSAGES_ARE_ON,
    TEST_MESSAGE,
    WELCOME_MESSAGE,
    Arrival,
    attention_message,
    media_message,
    media_notice,
    news_message,
    season_name,
    season_notice,
)
from medialab_orchestrator.services.release_news import News
from medialab_orchestrator.store.household import HouseholdStore
from medialab_orchestrator.store.jobs import JobStore, PipelineJob
from medialab_orchestrator.store.notifications import TOGETHER_WITHIN, NotificationStore, Update

SENT_RETENTION = timedelta(days=30)
SENT_HISTORY_LIMIT = 50
# Discord refuses a longer nonce.
_NONCE_LENGTH = 25

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notice_recipient (
    discord_user_id TEXT PRIMARY KEY,
    enabled_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notice_message (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_id  TEXT NOT NULL,
    kind          TEXT NOT NULL,
    content       TEXT NOT NULL DEFAULT '',
    nonce         TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    waiting_since TEXT NOT NULL,
    handed_out_at TEXT,
    sent_at       TEXT,
    message_id    TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_notice_message_state ON notice_message (state, recipient_id);
CREATE TABLE IF NOT EXISTS notice_line (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    notice_id    INTEGER NOT NULL REFERENCES notice_message (id) ON DELETE CASCADE,
    recipient_id TEXT NOT NULL,
    job_id       TEXT NOT NULL,
    text         TEXT NOT NULL,
    UNIQUE (job_id, recipient_id)
);
CREATE TABLE IF NOT EXISTS notice_poll (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    last_seen TEXT NOT NULL
);
"""


_ADDED_COLUMNS = {
    "notice_message": {
        "season_key": "TEXT",
        "season_name": "TEXT NOT NULL DEFAULT ''",
        # How many lines the message had when the bot got it.
        "lines_out": "INTEGER",
        "replaces": "TEXT",
    },
    "notice_line": {"episode": "INTEGER", "added_at": "TEXT", "added_by": "TEXT"},
}


class Line(NamedTuple):
    """What one person is told about one job or change."""

    text: str
    added_by: str | None = None
    season_key: str | None = None
    """Shared by what has one message together; ``None`` joins whatever waits."""
    season_name: str = ""
    episode: int | None = None


class NoticeKind(str, Enum):
    MEDIA = "media"
    NEWS = "news"
    """Release dates of followed titles."""
    ATTENTION = "attention"
    """What an admin has to look at."""
    TEST = "test"
    WELCOME = "welcome"


_SILENCED_BY_OFF = frozenset(
    {NoticeKind.MEDIA.value, NoticeKind.NEWS.value, NoticeKind.ATTENTION.value}
)


_WORDING = {
    NoticeKind.MEDIA: media_message,
    NoticeKind.NEWS: news_message,
    NoticeKind.ATTENTION: attention_message,
}


class RecipientNotApprovedError(Exception):
    """Only a person who may use the bot gets messages."""


class NoticeNotFoundError(Exception):
    """No message has this id."""


class NoticeNotFailedError(Exception):
    """Only a failed message can be sent again."""


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _bot_name(cur: sqlite3.Cursor, owner_id: str | None) -> str | None:
    """The name of somebody who adds things from Discord, without an account."""
    row = cur.execute(
        "SELECT display_name FROM bot_person WHERE ? || discord_user_id = ?",
        (DISCORD_CALLER_PREFIX, owner_id),
    ).fetchone()
    return row["display_name"] if row is not None else None


def _same_for_all(text: str, _discord_user_id: str) -> Line:
    return Line(text)


def _episode_line(job: PipelineJob, arrival: Arrival, text: str, added_by: str | None) -> Line:
    """Told together with the rest of its season, when it is a plain episode."""
    if not job.tmdb_id or job.season is None or job.episode is None or arrival is not Arrival.PLAIN:
        return Line(text)
    return Line(
        text,
        added_by=added_by,
        season_key=f"{job.tmdb_id}:{job.season}",
        season_name=season_name(job),
        episode=job.episode,
    )


def _new_nonce() -> str:
    return uuid.uuid4().hex[:_NONCE_LENGTH]


class NoticeStore:
    def __init__(self, jobs: JobStore, notifications: NotificationStore) -> None:
        self._jobs = jobs
        self._notifications = notifications
        self._household = HouseholdStore(jobs)
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)
            for table, columns in _ADDED_COLUMNS.items():
                present = {row["name"] for row in cur.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in present:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # Recipients

    def add_recipient(self, discord_user_id: str) -> None:
        with self._jobs.transaction() as cur:
            approved = cur.execute(
                "SELECT 1 FROM bot_person WHERE discord_user_id = ? AND state = ?",
                (discord_user_id, BotPersonState.APPROVED.value),
            ).fetchone()
            if approved is None:
                raise RecipientNotApprovedError(discord_user_id)
            self._enable(cur, discord_user_id)

    @staticmethod
    def _enable(cur: sqlite3.Cursor, discord_user_id: str) -> None:
        cur.execute(
            "INSERT OR IGNORE INTO notice_recipient (discord_user_id, enabled_at) VALUES (?, ?)",
            (discord_user_id, _stamp(_now())),
        )

    def remove_recipient(self, discord_user_id: str) -> None:
        """Stop messaging this person, including what has not reached them yet,
        except the hello: they may still use the bot."""
        with self._jobs.transaction() as cur:
            self.drop_recipient(cur, discord_user_id, keep_hello=True)

    @staticmethod
    def drop_recipient(
        cur: sqlite3.Cursor, discord_user_id: str, *, keep_hello: bool = False
    ) -> None:
        cur.execute("DELETE FROM notice_recipient WHERE discord_user_id = ?", (discord_user_id,))
        cur.execute(
            "DELETE FROM notice_message WHERE recipient_id = ? AND state != ?"
            " AND NOT (? AND kind = ? AND state = ?)",
            (
                discord_user_id,
                NoticeState.SENT.value,
                keep_hello,
                NoticeKind.WELCOME.value,
                NoticeState.WAITING.value,
            ),
        )

    def recipient_count(self) -> int:
        with self._jobs.transaction() as cur:
            return int(cur.execute("SELECT COUNT(*) FROM notice_recipient").fetchone()[0])

    # Writing messages

    def finish_job(
        self, job_id: str, detail: NoticeDetail, arrival: Arrival = Arrival.PLAIN
    ) -> PipelineJob:
        """Mark the job DONE, and store its notification and its message for
        everyone it is for, or do nothing."""
        people = {p.discord_user_id: p for p in self._household.people() if p.discord_user_id}
        names = {p.id: p.name for p in self._household.people()}

        def add(cur: sqlite3.Cursor, job: PipelineJob) -> None:
            text = media_notice(job, arrival)
            ready = Update(
                source=job.id,
                kind=NotificationKind.READY,
                media_type=job.media_type,
                # A download medialab did not start has no title.
                tmdb_id=job.tmdb_id or None,
                title=job.resolved_title or job.release_name,
                text=text,
            )
            self._notifications.add(cur, [ready])
            if detail is not NoticeDetail.OFF:

                def line(discord_user_id: str) -> Line | None:
                    """A general user hears about their own, an admin about whose it is.
                    Who has no account hears about everything."""
                    reader = people.get(discord_user_id)
                    own = _episode_line(job, arrival, text, None)
                    if detail is not NoticeDetail.FULL:
                        # Says the same for everything, so one message is enough.
                        own = Line(text)
                    if reader is None:
                        return own
                    if not reader.is_enabled or reader.state is not PersonState.APPROVED:
                        return None
                    if reader.id == job.added_by:
                        return own
                    if reader.role is not Role.ADMIN:
                        return None
                    name = names.get(job.added_by or "") or _bot_name(cur, job.added_by)
                    told = media_notice(job, arrival, name)
                    if own.season_key is None:
                        return Line(told)
                    return _episode_line(job, arrival, told, name)

                self._add_line(cur, NoticeKind.MEDIA, job.id, line)

        return self._jobs.finish_job(job_id, in_same_step=add)

    def add_news(self, cur: sqlite3.Cursor, news: Sequence[News], detail: NoticeDetail) -> None:
        self._notifications.add(
            cur,
            [
                Update(
                    source=change.key,
                    kind=change.kind,
                    media_type=change.item.media_type,
                    tmdb_id=change.item.tmdb_id,
                    title=change.item.title,
                    text=change.text,
                    poster_path=change.item.poster_path,
                )
                for change in news
            ],
        )
        if detail is NoticeDetail.OFF:
            return
        for change in news:
            if change.is_for_discord:
                self._add_line(
                    cur, NoticeKind.NEWS, change.key, partial(_same_for_all, change.text)
                )

    def add_attention(self, lines: dict[str, dict[str, str]]) -> bool:
        """What each admin is told, by item. False when none of them gets messages."""
        with self._jobs.transaction() as cur:
            on = {
                row["discord_user_id"]
                for row in cur.execute("SELECT discord_user_id FROM notice_recipient")
            }
            if not any(on & set(by_admin) for by_admin in lines.values()):
                return False
            for source, by_admin in lines.items():
                texts = {admin: Line(text) for admin, text in by_admin.items()}
                self._add_line(cur, NoticeKind.ATTENTION, source, texts.get)
        return True

    def _add_line(
        self,
        cur: sqlite3.Cursor,
        kind: NoticeKind,
        source: str,
        line_for: Callable[[str], Line | None],
    ) -> None:
        """Add a line to the open message of this kind of everyone it has one for.
        ``source``, a job or a change, reaches each person once."""
        for recipient in cur.execute("SELECT discord_user_id FROM notice_recipient").fetchall():
            recipient_id = recipient["discord_user_id"]
            line = line_for(recipient_id)
            if line is None:
                continue
            told = cur.execute(
                "SELECT 1 FROM notice_line WHERE job_id = ? AND recipient_id = ?",
                (source, recipient_id),
            ).fetchone()
            if told is not None:
                continue
            notice_id = self._open_message(cur, recipient_id, kind, line)
            if notice_id is None:
                notice_id = self._create(cur, recipient_id, kind)
                cur.execute(
                    "UPDATE notice_message SET season_key = ?, season_name = ? WHERE id = ?",
                    (line.season_key, line.season_name, notice_id),
                )
            cur.execute(
                "INSERT INTO notice_line (notice_id, recipient_id, job_id, text, episode, added_at,"
                " added_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    notice_id,
                    recipient_id,
                    source,
                    line.text,
                    line.episode,
                    _stamp(_now()),
                    line.added_by,
                ),
            )
            cur.execute(
                "UPDATE notice_message SET nonce = ? WHERE id = ? AND handed_out_at IS NULL",
                (_new_nonce(), notice_id),
            )

    def _open_message(
        self, cur: sqlite3.Cursor, recipient_id: str, kind: NoticeKind, line: Line
    ) -> int | None:
        """The message the line goes in. That of a season is reopened when it was sent,
        and takes the line also while it is out: what became of it then reopens it."""
        waiting = cur.execute(
            "SELECT id FROM notice_message WHERE recipient_id = ? AND kind = ?"
            " AND state = ? AND handed_out_at IS NULL AND season_key IS ?"
            " ORDER BY id DESC LIMIT 1",
            (recipient_id, kind.value, NoticeState.WAITING.value, line.season_key),
        ).fetchone()
        if waiting is not None:
            return int(waiting["id"])
        if line.season_key is None:
            return None
        recent = cur.execute(
            "SELECT id, state FROM notice_message WHERE recipient_id = ? AND season_key = ?"
            " AND state != ? AND (SELECT MAX(added_at) FROM notice_line"
            " WHERE notice_id = notice_message.id) >= ? ORDER BY id DESC LIMIT 1",
            (
                recipient_id,
                line.season_key,
                NoticeState.FAILED.value,
                _stamp(_now() - TOGETHER_WITHIN),
            ),
        ).fetchone()
        if recent is None:
            return None
        if recent["state"] == NoticeState.SENT.value:
            self._reopen(cur, recent["id"])
        return int(recent["id"])

    @staticmethod
    def _reopen(cur: sqlite3.Cursor, notice_id: int) -> None:
        """Sent again with what was added, in the place of what Discord has."""
        now = _stamp(_now())
        cur.execute(
            "UPDATE notice_message SET state = ?, replaces = message_id, nonce = ?,"
            " handed_out_at = NULL, lines_out = NULL, attempts = 0, sent_at = NULL,"
            " created_at = ?, waiting_since = ? WHERE id = ?",
            (NoticeState.WAITING.value, _new_nonce(), now, now, notice_id),
        )

    def add_test(self) -> int:
        """Queue a test message for everyone; how many people that is."""
        with self._jobs.transaction() as cur:
            recipients = cur.execute("SELECT discord_user_id FROM notice_recipient").fetchall()
            for recipient in recipients:
                self._create(cur, recipient["discord_user_id"], NoticeKind.TEST)
        return len(recipients)

    def add_welcome(self, cur: sqlite3.Cursor, discord_user_id: str) -> None:
        """Turn messages on for a person who was just approved, and queue the hello."""
        self._enable(cur, discord_user_id)
        self._create(cur, discord_user_id, NoticeKind.WELCOME)

    @staticmethod
    def _create(cur: sqlite3.Cursor, recipient_id: str, kind: NoticeKind) -> int:
        now = _stamp(_now())
        cur.execute(
            "INSERT INTO notice_message (recipient_id, kind, state, created_at, waiting_since)"
            " VALUES (?, ?, ?, ?, ?)",
            (recipient_id, kind.value, NoticeState.WAITING.value, now, now),
        )
        return int(cur.lastrowid or 0)

    # Delivery

    def hand_out(self, detail: NoticeDetail) -> list[PendingNotice]:
        """Every waiting message, worded for ``detail``, oldest first.

        Also records that the bot asked, and drops sent messages past their
        retention. While messages are off, the ones about media keep waiting.
        """
        now = _now()
        pending: list[PendingNotice] = []
        with self._jobs.transaction() as cur:
            self._mark_seen(cur, now)
            cur.execute(
                "DELETE FROM notice_message WHERE state = ? AND sent_at < ?",
                (NoticeState.SENT.value, _stamp(now - SENT_RETENTION)),
            )
            rows = cur.execute(
                "SELECT * FROM notice_message WHERE state = ? ORDER BY id",
                (NoticeState.WAITING.value,),
            ).fetchall()
            for row in rows:
                if detail is NoticeDetail.OFF and row["kind"] in _SILENCED_BY_OFF:
                    continue
                if row["kind"] == NoticeKind.ATTENTION.value and not (
                    self._household.is_admin_on_discord(cur, row["recipient_id"])
                ):
                    # No admin anymore since it was written.
                    cur.execute("DELETE FROM notice_message WHERE id = ?", (row["id"],))
                    continue
                content = self._content(cur, row, detail)
                nonce = row["nonce"] if content == row["content"] else _new_nonce()
                cur.execute(
                    "UPDATE notice_message SET content = ?, nonce = ?,"
                    " handed_out_at = COALESCE(handed_out_at, ?), lines_out = CASE"
                    " WHEN handed_out_at IS NULL THEN (SELECT COUNT(*) FROM notice_line"
                    " WHERE notice_id = notice_message.id) ELSE lines_out END WHERE id = ?",
                    (content, nonce, _stamp(now), row["id"]),
                )
                pending.append(
                    PendingNotice(
                        id=row["id"],
                        recipient_id=row["recipient_id"],
                        content=content,
                        nonce=nonce,
                        show_menu=row["kind"] == NoticeKind.WELCOME.value,
                        show_attention=row["kind"] == NoticeKind.ATTENTION.value,
                        replaces=row["replaces"],
                    )
                )
        return pending

    @staticmethod
    def _content(cur: sqlite3.Cursor, row: sqlite3.Row, detail: NoticeDetail) -> str:
        if row["kind"] == NoticeKind.TEST.value:
            return TEST_MESSAGE
        if row["kind"] == NoticeKind.WELCOME.value:
            if row["state"] == NoticeState.SENT.value:
                return str(row["content"])
            on = cur.execute(
                "SELECT 1 FROM notice_recipient WHERE discord_user_id = ?", (row["recipient_id"],)
            ).fetchone()
            told_when_ready = on is not None and detail is not NoticeDetail.OFF
            return f"{WELCOME_MESSAGE}\n{MESSAGES_ARE_ON}" if told_when_ready else WELCOME_MESSAGE
        # While it is out it says what it said, whatever was added since.
        is_out = row["state"] == NoticeState.WAITING.value and row["handed_out_at"] is not None
        lines = cur.execute(
            "SELECT text, episode, added_by FROM notice_line WHERE notice_id = ?"
            " ORDER BY id LIMIT ?",
            (row["id"], row["lines_out"] if is_out and row["lines_out"] else -1),
        ).fetchall()
        texts = [line["text"] for line in lines]
        episodes = {line["episode"] for line in lines}
        if row["season_key"] is not None:
            several = len(episodes) > 1
            newest = lines[-1]
            # Of several people nobody is named.
            names = {line["added_by"] for line in lines}
            name = newest["added_by"] if len(names) == 1 else None
            texts = [
                season_notice(row["season_name"], len(episodes), newest["episode"], name)
                if several
                else newest["text"]
            ]
        return _WORDING[NoticeKind(row["kind"])](texts, detail)

    def record(self, results: list[NoticeResult]) -> None:
        """Apply what Discord said. Only a message that is out for delivery
        changes, so a repeated report does nothing."""
        now = _stamp(_now())
        with self._jobs.transaction() as cur:
            for result in results:
                where = " WHERE id = ? AND state = ? AND handed_out_at IS NOT NULL"
                key = (result.id, NoticeState.WAITING.value)
                if result.outcome is NoticeOutcome.SENT:
                    # A late repeat names the message that is to be replaced.
                    cur.execute(
                        "UPDATE notice_message SET state = ?, sent_at = ?, message_id = ?,"
                        " replaces = NULL, attempts = attempts + 1, last_error = ''"
                        + where
                        + " AND (replaces IS NULL OR replaces IS NOT ?)",
                        (NoticeState.SENT.value, now, result.message_id, *key, result.message_id),
                    )
                    self._send_what_was_added(cur, result.id)
                elif result.outcome is NoticeOutcome.FAILED:
                    cur.execute(
                        "UPDATE notice_message SET state = ?, attempts = attempts + 1,"
                        " last_error = ?" + where,
                        (NoticeState.FAILED.value, result.error, *key),
                    )
                else:
                    cur.execute(
                        "UPDATE notice_message SET handed_out_at = NULL,"
                        " attempts = attempts + 1, last_error = ?" + where,
                        (result.error, *key),
                    )

    def _send_what_was_added(self, cur: sqlite3.Cursor, notice_id: int) -> None:
        """An episode that came in while the message was on its way."""
        added = cur.execute(
            "SELECT 1 FROM notice_message WHERE id = ? AND state = ? AND season_key IS NOT NULL"
            " AND lines_out < (SELECT COUNT(*) FROM notice_line WHERE notice_id = ?)",
            (notice_id, NoticeState.SENT.value, notice_id),
        ).fetchone()
        if added is not None:
            self._reopen(cur, notice_id)

    def retry(self, notice_id: int) -> None:
        with self._jobs.transaction() as cur:
            row = cur.execute(
                "SELECT state FROM notice_message WHERE id = ?", (notice_id,)
            ).fetchone()
            if row is None:
                raise NoticeNotFoundError(notice_id)
            if row["state"] != NoticeState.FAILED.value:
                raise NoticeNotFailedError(notice_id)
            cur.execute(
                "UPDATE notice_message SET state = ?, waiting_since = ?, handed_out_at = NULL,"
                " nonce = ? WHERE id = ?",
                (NoticeState.WAITING.value, _stamp(_now()), _new_nonce(), notice_id),
            )

    # Reading

    def history(self, detail: NoticeDetail) -> list[NoticeView]:
        """Everything undelivered plus the latest sent messages, newest first.

        Worded for ``detail`` as it is now, so turning it down also hides the
        titles of messages sent earlier.
        """
        with self._jobs.transaction() as cur:
            rows = cur.execute(
                "SELECT * FROM notice_message WHERE state != ? OR id IN"
                " (SELECT id FROM notice_message WHERE state = ?"
                " ORDER BY created_at DESC, id DESC LIMIT ?) ORDER BY created_at DESC, id DESC",
                (NoticeState.SENT.value, NoticeState.SENT.value, SENT_HISTORY_LIMIT),
            ).fetchall()
            return [
                NoticeView(
                    id=row["id"],
                    recipient_id=row["recipient_id"],
                    content=self._content(cur, row, detail),
                    state=NoticeState(row["state"]),
                    created_at=row["created_at"],
                    sent_at=row["sent_at"],
                    attempts=row["attempts"],
                    last_error=row["last_error"],
                )
                for row in rows
            ]

    def has_failed(self) -> bool:
        with self._jobs.transaction() as cur:
            row = cur.execute(
                "SELECT 1 FROM notice_message WHERE state = ? LIMIT 1",
                (NoticeState.FAILED.value,),
            ).fetchone()
        return row is not None

    def oldest_waiting(self, detail: NoticeDetail) -> datetime | None:
        """Since when the oldest message that should go out has waited."""
        query = "SELECT MIN(waiting_since) FROM notice_message WHERE state = ?"
        params = [NoticeState.WAITING.value]
        if detail is NoticeDetail.OFF:
            query += f" AND kind NOT IN ({', '.join('?' * len(_SILENCED_BY_OFF))})"
            params += sorted(_SILENCED_BY_OFF)
        with self._jobs.transaction() as cur:
            value = cur.execute(query, params).fetchone()[0]
        return datetime.fromisoformat(value) if value else None

    def last_seen(self) -> datetime | None:
        """When the bot last asked for messages."""
        with self._jobs.transaction() as cur:
            row = cur.execute("SELECT last_seen FROM notice_poll").fetchone()
        return datetime.fromisoformat(row["last_seen"]) if row is not None else None

    @staticmethod
    def _mark_seen(cur: sqlite3.Cursor, now: datetime) -> None:
        cur.execute(
            "INSERT INTO notice_poll (id, last_seen) VALUES (1, ?)"
            " ON CONFLICT (id) DO UPDATE SET last_seen = excluded.last_seen",
            (_stamp(now),),
        )

"""Who may use the Discord bot.

The table lives in the job database, next to the message tables, so approving or
removing a person and what happens to their messages is one step.
"""

import sqlite3
from datetime import UTC, datetime

from medialab_contracts import BotPerson, BotPersonState

from medialab_orchestrator.store.jobs import JobStore
from medialab_orchestrator.store.notices import NoticeStore

# Anyone who shares a server with the bot can write to it, so the list of
# people waiting is bounded.
MAX_WAITING_PEOPLE = 20
# People who had messages on before there was a list; their names follow when
# they write to the bot.
UNKNOWN_NAME = "unknown"

_SCHEMA = """
CREATE TABLE bot_person (
    discord_user_id TEXT PRIMARY KEY,
    username        TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    state           TEXT NOT NULL,
    last_seen_at    TEXT
)
"""

_SELECT = (
    "SELECT bot_person.*, EXISTS (SELECT 1 FROM notice_recipient"
    " WHERE notice_recipient.discord_user_id = bot_person.discord_user_id) AS messages_on"
    " FROM bot_person"
)


class BotPersonNotFoundError(Exception):
    """Nobody with this id is on the list."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _person(row: sqlite3.Row) -> BotPerson:
    return BotPerson(
        discord_user_id=row["discord_user_id"],
        username=row["username"],
        display_name=row["display_name"],
        state=BotPersonState(row["state"]),
        last_seen_at=row["last_seen_at"],
        messages_on=bool(row["messages_on"]),
    )


class BotPeopleStore:
    def __init__(self, jobs: JobStore, notices: NoticeStore) -> None:
        self._jobs = jobs
        self._notices = notices
        with jobs.transaction() as cur:
            exists = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bot_person'"
            ).fetchone()
            if exists is None:
                cur.execute(_SCHEMA)
                cur.execute(
                    "INSERT INTO bot_person (discord_user_id, username, display_name, state)"
                    " SELECT discord_user_id, ?, ?, ? FROM notice_recipient",
                    (UNKNOWN_NAME, UNKNOWN_NAME, BotPersonState.APPROVED.value),
                )

    def list_people(self) -> list[BotPerson]:
        """Approved people first, then those waiting, newest first."""
        with self._jobs.transaction() as cur:
            rows = cur.execute(
                f"{_SELECT} ORDER BY state = ? DESC,"
                " CASE WHEN state = ? THEN username END, last_seen_at DESC, rowid DESC",
                (BotPersonState.APPROVED.value, BotPersonState.APPROVED.value),
            ).fetchall()
        return [_person(row) for row in rows]

    def seen(self, discord_user_id: str, username: str, display_name: str) -> BotPerson:
        """Note that this person wrote to the bot. Never changes who is approved."""
        with self._jobs.transaction() as cur:
            cur.execute(
                "INSERT INTO bot_person"
                " (discord_user_id, username, display_name, state, last_seen_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (discord_user_id) DO UPDATE SET"
                " username = excluded.username, display_name = excluded.display_name,"
                " last_seen_at = excluded.last_seen_at",
                (discord_user_id, username, display_name, BotPersonState.WAITING.value, _now()),
            )
            cur.execute(
                "DELETE FROM bot_person WHERE state = ? AND discord_user_id NOT IN"
                " (SELECT discord_user_id FROM bot_person WHERE state = ?"
                " ORDER BY last_seen_at DESC, rowid DESC LIMIT ?)",
                (BotPersonState.WAITING.value, BotPersonState.WAITING.value, MAX_WAITING_PEOPLE),
            )
            return self._get(cur, discord_user_id)

    def approve(self, discord_user_id: str) -> BotPerson:
        """Let this person in, turn their messages on and queue a hello. Approving
        twice does this once, so messages turned off since stay off."""
        with self._jobs.transaction() as cur:
            person = self._get(cur, discord_user_id)
            if person.state is not BotPersonState.APPROVED:
                cur.execute(
                    "UPDATE bot_person SET state = ? WHERE discord_user_id = ?",
                    (BotPersonState.APPROVED.value, discord_user_id),
                )
                self._notices.add_welcome(cur, discord_user_id)
            return self._get(cur, discord_user_id)

    def remove(self, discord_user_id: str) -> None:
        """Forget this person, their messages setting and what has not reached them."""
        with self._jobs.transaction() as cur:
            self._get(cur, discord_user_id)
            cur.execute("DELETE FROM bot_person WHERE discord_user_id = ?", (discord_user_id,))
            self._notices.drop_recipient(cur, discord_user_id)

    @staticmethod
    def _get(cur: sqlite3.Cursor, discord_user_id: str) -> BotPerson:
        row = cur.execute(f"{_SELECT} WHERE discord_user_id = ?", (discord_user_id,)).fetchone()
        if row is None:
            raise BotPersonNotFoundError(discord_user_id)
        return _person(row)

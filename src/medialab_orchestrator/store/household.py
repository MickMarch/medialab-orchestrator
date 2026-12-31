"""Who uses medialab: the people who signed in with a Jellyfin account.

The table lives in the job database. A session is ``<person id>.<session key>``; the
key is written anew when somebody is let in, so removing a person ends every
session of theirs.
"""

import hmac
import secrets
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from medialab_contracts import (
    DISCORD_CALLER_PREFIX,
    HouseholdPerson,
    JellyfinAccount,
    PersonState,
    Role,
)

from medialab_orchestrator.store.jobs import JobStore

SESSION_SEPARATOR = "."
_SESSION_KEY_BYTES = 32
# Often enough to see who still uses medialab, without a write for every call.
_SEEN_EVERY = timedelta(minutes=5)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS household_person (
    id              TEXT PRIMARY KEY,
    account_name    TEXT NOT NULL,
    name            TEXT,
    role            TEXT NOT NULL,
    state           TEXT NOT NULL,
    is_enabled      INTEGER NOT NULL DEFAULT 1,
    discord_user_id TEXT UNIQUE,
    picture_tag     TEXT,
    session_key     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    last_seen_at    TEXT
);
"""

_IS_ADMIN = "role = 'admin' AND state = 'approved' AND is_enabled"


class PersonNotFoundError(Exception):
    """Nobody with this id has signed in."""


class LastAdminError(Exception):
    """Nobody would be left who can let people in."""


class DiscordTakenError(Exception):
    """The Discord person is connected to somebody else."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _new_key() -> str:
    return secrets.token_urlsafe(_SESSION_KEY_BYTES)


def _person(row: sqlite3.Row) -> HouseholdPerson:
    return HouseholdPerson(
        id=row["id"],
        name=row["name"] or row["account_name"],
        account_name=row["account_name"],
        role=Role(row["role"]),
        state=PersonState(row["state"]),
        is_enabled=bool(row["is_enabled"]),
        discord_user_id=row["discord_user_id"],
        picture_tag=row["picture_tag"],
        last_seen_at=row["last_seen_at"],
    )


class HouseholdStore:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs
        with jobs.transaction() as cur:
            cur.executescript(_SCHEMA)

    # Reading

    def people(self) -> list[HouseholdPerson]:
        """Approved people first, then those waiting, each by name."""
        with self._jobs.transaction() as cur:
            rows = cur.execute("SELECT * FROM household_person").fetchall()
        people = [_person(row) for row in rows]
        return sorted(people, key=lambda p: (p.state is PersonState.WAITING, p.name.casefold()))

    def get(self, person_id: str) -> HouseholdPerson:
        with self._jobs.transaction() as cur:
            return _person(self._row(cur, person_id))

    def by_discord(self, discord_user_id: str) -> HouseholdPerson | None:
        with self._jobs.transaction() as cur:
            row = cur.execute(
                "SELECT * FROM household_person WHERE discord_user_id = ?", (discord_user_id,)
            ).fetchone()
        return _person(row) if row is not None else None

    def role_of(self, owner_id: str) -> Role:
        """The role of whoever added something. Somebody who left, and a Discord
        person without an account, has the rights of a general user."""
        if owner_id.startswith(DISCORD_CALLER_PREFIX):
            return Role.GENERAL
        try:
            return self.get(owner_id).role
        except PersonNotFoundError:
            return Role.GENERAL

    # Sessions

    def session(self, person_id: str) -> str:
        with self._jobs.transaction() as cur:
            key = self._row(cur, person_id)["session_key"]
        return f"{person_id}{SESSION_SEPARATOR}{key}"

    def signed_in(self, session: str) -> HouseholdPerson | None:
        """Whose session this is, while they may use medialab."""
        person_id, _, key = session.partition(SESSION_SEPARATOR)
        now = _now()
        with self._jobs.transaction() as cur:
            row = cur.execute(
                "SELECT * FROM household_person WHERE id = ?", (person_id,)
            ).fetchone()
            if row is None or not hmac.compare_digest(key.encode(), row["session_key"].encode()):
                return None
            person = _person(row)
            if person.state is not PersonState.APPROVED or not person.is_enabled:
                return None
            if person.last_seen_at is None or person.last_seen_at < now - _SEEN_EVERY:
                cur.execute(
                    "UPDATE household_person SET last_seen_at = ? WHERE id = ?",
                    (_stamp(now), person_id),
                )
        return person

    @staticmethod
    def is_admin_on_discord(cur: sqlite3.Cursor, discord_user_id: str) -> bool:
        """Within a step of another store."""
        row = cur.execute(
            f"SELECT 1 FROM household_person WHERE discord_user_id = ? AND {_IS_ADMIN}",
            (discord_user_id,),
        ).fetchone()
        return row is not None

    # Changing

    def arrived(self, account: JellyfinAccount) -> HouseholdPerson:
        """Somebody gave the right password of this account. Whoever is new waits."""
        now = _stamp(_now())
        with self._jobs.transaction() as cur:
            cur.execute(
                "INSERT INTO household_person (id, account_name, role, state, picture_tag,"
                " session_key, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET account_name = excluded.account_name,"
                " picture_tag = excluded.picture_tag, last_seen_at = excluded.last_seen_at,"
                " is_enabled = 1",
                (
                    account.id,
                    account.name,
                    Role.GENERAL.value,
                    PersonState.WAITING.value,
                    account.picture_tag,
                    _new_key(),
                    now,
                    now,
                ),
            )
            return _person(self._row(cur, account.id))

    def approve(self, person_id: str, role: Role) -> HouseholdPerson:
        """Let this person in. Whoever is in already keeps their role."""
        with self._jobs.transaction() as cur:
            self._row(cur, person_id)
            cur.execute(
                "UPDATE household_person SET state = ?, role = ?, session_key = ?"
                " WHERE id = ? AND state = ?",
                (
                    PersonState.APPROVED.value,
                    role.value,
                    _new_key(),
                    person_id,
                    PersonState.WAITING.value,
                ),
            )
            return _person(self._row(cur, person_id))

    def rename(self, person_id: str, name: str) -> None:
        with self._jobs.transaction() as cur:
            self._row(cur, person_id)
            cur.execute("UPDATE household_person SET name = ? WHERE id = ?", (name, person_id))

    def set_role(self, person_id: str, role: Role) -> None:
        with self._jobs.transaction() as cur:
            self._row(cur, person_id)
            if role is not Role.ADMIN:
                self._keep_an_admin(cur, person_id)
            cur.execute(
                "UPDATE household_person SET role = ? WHERE id = ?", (role.value, person_id)
            )

    def connect_discord(self, person_id: str, discord_user_id: str | None) -> None:
        with self._jobs.transaction() as cur:
            self._row(cur, person_id)
            other = cur.execute(
                "SELECT * FROM household_person WHERE discord_user_id = ? AND id != ?",
                (discord_user_id, person_id),
            ).fetchone()
            if other is not None:
                raise DiscordTakenError(_person(other).name)
            cur.execute(
                "UPDATE household_person SET discord_user_id = ? WHERE id = ?",
                (discord_user_id, person_id),
            )

    def disconnect_discord(self, discord_user_id: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE household_person SET discord_user_id = NULL WHERE discord_user_id = ?",
                (discord_user_id,),
            )

    def set_picture(self, person_id: str, picture_tag: str | None) -> HouseholdPerson:
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE household_person SET picture_tag = ? WHERE id = ?", (picture_tag, person_id)
            )
            return _person(self._row(cur, person_id))

    def end_sessions(self, person_id: str) -> None:
        with self._jobs.transaction() as cur:
            cur.execute(
                "UPDATE household_person SET session_key = ? WHERE id = ?", (_new_key(), person_id)
            )

    def remove(self, person_id: str) -> HouseholdPerson:
        """Forget this person, which ends their sessions. What they added stays."""
        with self._jobs.transaction() as cur:
            person = _person(self._row(cur, person_id))
            self._keep_an_admin(cur, person_id)
            cur.execute("DELETE FROM household_person WHERE id = ?", (person_id,))
        return person

    def follow_accounts(self, accounts: Sequence[JellyfinAccount]) -> None:
        """What Jellyfin says now. Whoever waits and has no account anymore is dropped.
        Being disabled ends the sessions, also for when the account is enabled again."""
        known = {account.id: account for account in accounts}
        with self._jobs.transaction() as cur:
            for row in cur.execute("SELECT * FROM household_person").fetchall():
                account = known.get(row["id"])
                if account is None and row["state"] == PersonState.WAITING.value:
                    cur.execute("DELETE FROM household_person WHERE id = ?", (row["id"],))
                elif account is None:
                    cur.execute(
                        "UPDATE household_person SET is_enabled = 0, session_key = ? WHERE id = ?",
                        (_new_key(), row["id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE household_person SET is_enabled = ?, account_name = ?,"
                        " picture_tag = ?, session_key = ? WHERE id = ?",
                        (
                            account.is_enabled,
                            account.name,
                            account.picture_tag,
                            row["session_key"] if account.is_enabled else _new_key(),
                            account.id,
                        ),
                    )

    @staticmethod
    def _keep_an_admin(cur: sqlite3.Cursor, person_id: str) -> None:
        """Refuse to lose this one when nobody else can let people in."""
        admins = cur.execute(f"SELECT id FROM household_person WHERE {_IS_ADMIN}").fetchall()
        if [row["id"] for row in admins] == [person_id]:
            raise LastAdminError(person_id)

    @staticmethod
    def _row(cur: sqlite3.Cursor, person_id: str) -> sqlite3.Row:
        row = cur.execute("SELECT * FROM household_person WHERE id = ?", (person_id,)).fetchone()
        if row is None:
            raise PersonNotFoundError(person_id)
        return row

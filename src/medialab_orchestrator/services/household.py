"""Signing in, who is asking, and what a person may do. See "Part 3" in
``docs/specs/household.md``.

Jellyfin knows the passwords; who is let in, and as what, is decided here.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace

from fastapi import status as fastapi_status
from medialab_contracts import (
    DISCORD_CALLER_PREFIX,
    EMERGENCY_CALLER,
    AddedBy,
    BotPerson,
    BotPersonState,
    HouseholdPerson,
    JellyfinAccount,
    MediaType,
    PersonState,
    PersonUpdate,
    Role,
    SignInRequest,
    SignInResult,
    WatchlistItem,
)

from medialab_orchestrator.clients import JellyfinClient
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.limits import Limits
from medialab_orchestrator.store import JobStore, WatchlistStore
from medialab_orchestrator.store.attention import DoneWithStore
from medialab_orchestrator.store.bot_people import BotPeopleStore, BotPersonNotFoundError
from medialab_orchestrator.store.household import (
    DiscordTakenError,
    HouseholdStore,
    LastAdminError,
    PersonNotFoundError,
)
from medialab_orchestrator.store.wishes import WishStore

ACCOUNTS_EVERY_SECONDS = 15 * 60
TRIES_WINDOW_SECONDS = 15 * 60
TRIES_PER_NAME = 5
TRIES_PER_ADDRESS = 20


@dataclass(frozen=True)
class Asker:
    """Who a call is for."""

    role: Role
    id: str | None = None
    """Goes with what they add. ``None`` for the emergency key and for a service."""
    name: str | None = None
    person: HouseholdPerson | None = None
    discord_user_id: str | None = None
    is_from_discord: bool = False
    is_service: bool = False
    """The bot or the web UI itself, for nobody in particular."""

    @property
    def is_admin(self) -> bool:
        return self.role is Role.ADMIN and not self.is_service


SERVICE = Asker(role=Role.GENERAL, is_service=True)
EMERGENCY = Asker(role=Role.ADMIN)


def _refusal(status_code: int, code: ErrorCode, detail: str) -> AppException:
    return AppException(status_code=status_code, code=code, detail=detail)


def signed_out() -> AppException:
    return _refusal(
        fastapi_status.HTTP_401_UNAUTHORIZED, ErrorCode.SIGNED_OUT, "Sign in to medialab first."
    )


def admin_only() -> AppException:
    return _refusal(
        fastapi_status.HTTP_403_FORBIDDEN, ErrorCode.ADMIN_ONLY, "Only an admin can do this."
    )


def _conflict(detail: str) -> AppException:
    return _refusal(fastapi_status.HTTP_409_CONFLICT, ErrorCode.INVALID_INPUT, detail)


def _nobody(person_id: str) -> AppException:
    return _refusal(
        fastapi_status.HTTP_404_NOT_FOUND,
        ErrorCode.PERSON_NOT_FOUND,
        f"Nobody with the id {person_id} is on the list.",
    )


class Tries:
    """How often a name, and an address, may be tried."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._failed: defaultdict[tuple[str, str], list[float]] = defaultdict(list)

    @contextmanager
    def one(self, account_name: str, address: str) -> Iterator[None]:
        """Counted before the password is asked about, so that many at once do
        not all get through. Only a refused password stays counted."""
        now = self._clock()
        for key, times in list(self._failed.items()):
            recent = [at for at in times if now - at < TRIES_WINDOW_SECONDS]
            if recent:
                self._failed[key] = recent
            else:
                del self._failed[key]
        name_key, address_key = ("name", account_name.strip().casefold()), ("address", address)
        if (
            len(self._failed.get(name_key, ())) >= TRIES_PER_NAME
            or len(self._failed.get(address_key, ())) >= TRIES_PER_ADDRESS
        ):
            raise _refusal(
                fastapi_status.HTTP_429_TOO_MANY_REQUESTS,
                ErrorCode.TOO_MANY_TRIES,
                "Too many tries. Wait 15 minutes, then try again.",
            )
        for key in (name_key, address_key):
            self._failed[key].append(now)
        try:
            yield
        except AppException as exc:
            if exc.code is not ErrorCode.SIGN_IN_REFUSED:
                self._take_back(now, name_key, address_key)
            raise
        except BaseException:
            self._take_back(now, name_key, address_key)
            raise
        self._failed.pop(name_key, None)
        self._take_back(now, address_key)

    def _take_back(self, at: float, *keys: tuple[str, str]) -> None:
        for key in keys:
            times = self._failed.get(key)
            if times and at in times:
                times.remove(at)


class Household:
    def __init__(
        self,
        *,
        store: JobStore,
        watchlist: WatchlistStore,
        bot_people: BotPeopleStore,
        jellyfin_client: JellyfinClient,
        limits: Limits,
    ) -> None:
        self._jobs = store
        self._watchlist = watchlist
        self._bot_people = bot_people
        self._jellyfin = jellyfin_client
        self._limits = limits
        self.people = HouseholdStore(store)
        self._done_with = DoneWithStore(store)
        self._wishes = WishStore(store)
        self._tries = Tries()

    # Signing in

    async def sign_in(self, request: SignInRequest) -> SignInResult:
        with self._tries.one(request.account_name, request.address):
            account = await self._jellyfin.check_account(request)
        person = self.people.arrived(account)
        if person.state is PersonState.APPROVED:
            return SignInResult(state=person.state, session=self.people.session(person.id))
        app_logger.info("Somebody new waits to be let in.")
        return SignInResult(
            state=person.state,
            admins=[p.name for p in self.admins()],
        )

    async def run(self) -> None:
        """Ask Jellyfin now and then who still has an account."""
        while True:
            await self.follow_accounts()
            await asyncio.sleep(ACCOUNTS_EVERY_SECONDS)

    async def follow_accounts(self) -> None:
        """Never raises. While Jellyfin does not answer, its last answer counts."""
        if not self.people.people():
            return
        try:
            accounts = await self._jellyfin.accounts()
        except Exception as exc:  # noqa: BLE001 - the loop must go on
            app_logger.warning("Jellyfin accounts not read: %s", type(exc).__name__)
            return
        if accounts:
            self.people.follow_accounts(accounts)

    # Who is asking

    def asker(self, header: str | None) -> Asker:
        """Raises for anybody who may not use medialab."""
        if header is None:
            return SERVICE
        if header == EMERGENCY_CALLER:
            return EMERGENCY
        if header.startswith(DISCORD_CALLER_PREFIX):
            return self._from_discord(header.removeprefix(DISCORD_CALLER_PREFIX))
        person = self.people.signed_in(header)
        if person is None:
            raise signed_out()
        return _as_asker(person)

    def _from_discord(self, discord_user_id: str) -> Asker:
        known = self._discord_person(discord_user_id)
        if known is None or known.state is not BotPersonState.APPROVED:
            raise signed_out()
        person = self.people.by_discord(discord_user_id)
        if person is None:
            return Asker(
                role=Role.GENERAL,
                id=f"{DISCORD_CALLER_PREFIX}{discord_user_id}",
                name=known.display_name,
                discord_user_id=discord_user_id,
                is_from_discord=True,
            )
        if person.state is not PersonState.APPROVED or not person.is_enabled:
            raise signed_out()
        return replace(_as_asker(person), is_from_discord=True)

    def _discord_person(self, discord_user_id: str) -> BotPerson | None:
        people = self._bot_people.list_people()
        return next((p for p in people if p.discord_user_id == discord_user_id), None)

    def is_still(self, asker: Asker) -> bool:
        """Whether somebody may go on with what they started: that can take minutes."""
        if asker.id is None:
            return True
        try:
            if asker.is_from_discord and asker.discord_user_id:
                role = self._from_discord(asker.discord_user_id).role
            else:
                person = self.people.get(asker.id)
                if person.state is not PersonState.APPROVED or not person.is_enabled:
                    return False
                role = person.role
        except (AppException, PersonNotFoundError):
            return False
        return role in (asker.role, Role.ADMIN)

    # What they may do

    def may_change(self, asker: Asker, media_type: MediaType, tmdb_id: int) -> bool:
        """An admin everything, anyone else what they added."""
        if asker.is_admin:
            return True
        item = self._watchlist.get(media_type, tmdb_id)
        if item is None:
            return True
        return item.added_by is not None and item.added_by.id == asker.id

    def not_yours(self, media_type: MediaType, tmdb_id: int) -> AppException:
        item = self._watchlist.get(media_type, tmdb_id)
        owner = self.named(item.added_by) if item is not None else None
        who = f"{owner.name} added this title" if owner else "An admin added this title"
        return _refusal(
            fastapi_status.HTTP_403_FORBIDDEN,
            ErrorCode.NOT_YOURS,
            f"{who}, so only they or an admin can change it.",
        )

    # Names

    def names(self) -> dict[str, AddedBy]:
        """Everyone who can have added something."""
        names = {
            f"{DISCORD_CALLER_PREFIX}{p.discord_user_id}": AddedBy(
                id=f"{DISCORD_CALLER_PREFIX}{p.discord_user_id}", name=p.display_name
            )
            for p in self._bot_people.list_people()
        }
        for person in self.people.people():
            names[person.id] = AddedBy(
                id=person.id, name=person.name, picture_tag=person.picture_tag
            )
        return names

    def named(self, added_by: AddedBy | None) -> AddedBy | None:
        """``None`` for somebody who is gone."""
        return self.names().get(added_by.id) if added_by is not None else None

    def dressed(self, items: list[WatchlistItem]) -> list[WatchlistItem]:
        """With who added each, and whether the rest waits for an admin."""
        names = self.names()
        waiting = {(r.media_type, r.tmdb_id) for r in self._limits.requests.all() if r.is_listed}
        return [
            item.model_copy(
                update={
                    "added_by": names.get(item.added_by.id) if item.added_by else None,
                    "waits_for_admin": (item.media_type, item.tmdb_id) in waiting,
                }
            )
            for item in items
        ]

    # Changing people

    def waiting(self) -> list[HouseholdPerson]:
        return [p for p in self.people.people() if p.state is PersonState.WAITING]

    def admins(self) -> list[HouseholdPerson]:
        return [p for p in self.people.people() if _is_active_admin(p)]

    def approve(self, person_id: str, role: Role) -> HouseholdPerson:
        try:
            return self.people.approve(person_id, role)
        except PersonNotFoundError as exc:
            raise _nobody(person_id) from exc

    def update(self, asker: Asker, person_id: str, change: PersonUpdate) -> HouseholdPerson:
        """Anyone may change their own name; the rest takes an admin, on the website."""
        is_about_access = change.role is not None or change.discord_user_id is not None
        if is_about_access and (not asker.is_admin or asker.is_from_discord):
            raise admin_only()
        try:
            person = self.people.get(person_id)
            if person.state is not PersonState.APPROVED:
                raise _conflict("Approve this person first.")
            if change.discord_user_id is not None:
                self._connect(person_id, change.discord_user_id)
            if change.role is not None:
                self.people.set_role(person_id, change.role)
            if change.name is not None:
                self.people.rename(person_id, change.name)
            return self.people.get(person_id)
        except PersonNotFoundError as exc:
            raise _nobody(person_id) from exc
        except LastAdminError as exc:
            raise _last_admin() from exc
        except DiscordTakenError as exc:
            raise _conflict(f"This Discord person is connected to {exc.name} already.") from exc

    def _connect(self, person_id: str, discord_user_id: str) -> None:
        if not discord_user_id:
            self.people.connect_discord(person_id, None)
            return
        known = self._discord_person(discord_user_id)
        if known is None or known.state is not BotPersonState.APPROVED:
            raise _conflict("Approve this Discord person first.")
        self.people.connect_discord(person_id, discord_user_id)
        before = f"{DISCORD_CALLER_PREFIX}{discord_user_id}"
        self._watchlist.change_owner(before, person_id)
        self._jobs.change_owner(before, person_id)
        self._limits.requests.change_owner(before, person_id)
        self._done_with.change_owner(before, person_id)
        self._wishes.change_owner(before, person_id)

    def sign_out(self, person_id: str) -> None:
        """On every device; Discord stays as it is."""
        self.require(person_id)
        self.people.end_sessions(person_id)

    def remove(self, person_id: str) -> None:
        """Signs them out everywhere, Discord included. What they added stays."""
        try:
            person = self.people.remove(person_id)
        except PersonNotFoundError as exc:
            raise _nobody(person_id) from exc
        except LastAdminError as exc:
            raise _last_admin() from exc
        if person.discord_user_id is not None:
            try:
                self._bot_people.remove(person.discord_user_id)
            except BotPersonNotFoundError:
                app_logger.info("Their Discord access was gone already.")

    def picture_saved(self, account: JellyfinAccount) -> HouseholdPerson:
        return self._set_picture(account.id, account.picture_tag)

    def picture_removed(self, person_id: str) -> HouseholdPerson:
        return self._set_picture(person_id, None)

    def _set_picture(self, person_id: str, tag: str | None) -> HouseholdPerson:
        try:
            return self.people.set_picture(person_id, tag)
        except PersonNotFoundError as exc:
            raise _nobody(person_id) from exc

    def require(self, person_id: str) -> HouseholdPerson:
        try:
            return self.people.get(person_id)
        except PersonNotFoundError as exc:
            raise _nobody(person_id) from exc


def _is_active_admin(person: HouseholdPerson) -> bool:
    return person.role is Role.ADMIN and person.state is PersonState.APPROVED and person.is_enabled


def _as_asker(person: HouseholdPerson) -> Asker:
    return Asker(
        role=person.role,
        id=person.id,
        name=person.name,
        person=person,
        discord_user_id=person.discord_user_id,
    )


def _last_admin() -> AppException:
    return _conflict("This is the only admin. Make somebody else an admin first.")

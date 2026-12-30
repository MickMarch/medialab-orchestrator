"""Who may use the bot: seen, approved, removed, and what that does to their messages."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from medialab_contracts import (
    BotPersonState,
    NoticeDetail,
    NoticeOutcome,
    NoticeResult,
    NoticeState,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services.notify import MESSAGES_ARE_ON, WELCOME_MESSAGE
from medialab_orchestrator.store import JobStore
from medialab_orchestrator.store.bot_people import (
    MAX_WAITING_PEOPLE,
    BotPeopleStore,
    BotPersonNotFoundError,
)
from medialab_orchestrator.store.notices import NoticeStore, RecipientNotApprovedError
from medialab_orchestrator.store.notifications import NotificationStore

MICK = "100000000000000001"
SAM = "100000000000000002"
PEOPLE = "/api/v1/bot/people"
NAMES = {"username": "mick", "display_name": "Mick"}


@pytest.fixture(autouse=True)
def _settings(mocker) -> None:
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)


def test_a_person_who_writes_waits_for_approval(bot_people: BotPeopleStore) -> None:
    person = bot_people.seen(MICK, "mick", "Mick")
    assert person.state is BotPersonState.WAITING
    assert person.last_seen_at is not None
    assert bot_people.list_people() == [person]


def test_writing_again_updates_the_names_and_keeps_the_approval(
    bot_people: BotPeopleStore,
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    person = bot_people.seen(MICK, "mick2", "Mick M")
    assert (person.username, person.display_name) == ("mick2", "Mick M")
    assert person.state is BotPersonState.APPROVED


def test_only_the_newest_waiting_people_are_kept_and_nobody_approved_goes(
    bot_people: BotPeopleStore,
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    for number in range(MAX_WAITING_PEOPLE + 1):
        bot_people.seen(str(number + 1), f"user{number}", "User")
    people = bot_people.list_people()
    assert people[0].discord_user_id == MICK
    assert len(people) == MAX_WAITING_PEOPLE + 1
    assert "1" not in {p.discord_user_id for p in people}
    assert people[1].discord_user_id == str(MAX_WAITING_PEOPLE + 1)


def test_approving_says_hello_with_the_menu_once(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    bot_people.approve(MICK)
    [hello] = notices.hand_out(NoticeDetail.OFF)
    assert (hello.recipient_id, hello.content, hello.show_menu) == (MICK, WELCOME_MESSAGE, True)
    assert notices.recipient_count() == 1


def test_approving_turns_messages_on_and_the_hello_says_so(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    [hello] = notices.hand_out(NoticeDetail.DISCREET)
    assert hello.content == f"{WELCOME_MESSAGE}\n{MESSAGES_ARE_ON}"
    notices.remove_recipient(MICK)
    bot_people.approve(MICK)
    assert notices.recipient_count() == 0, "turned off by the person, so it stays off"


def test_the_list_says_who_gets_messages(bot_people: BotPeopleStore, notices: NoticeStore) -> None:
    assert bot_people.seen(MICK, "mick", "Mick").messages_on is False
    assert bot_people.approve(MICK).messages_on is True
    notices.remove_recipient(MICK)
    assert [p.messages_on for p in bot_people.list_people()] == [False]


def test_messages_off_before_the_hello_keeps_the_hello(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    notices.remove_recipient(MICK)
    [hello] = notices.hand_out(NoticeDetail.FULL)
    assert hello.content == WELCOME_MESSAGE
    bot_people.remove(MICK)
    assert notices.hand_out(NoticeDetail.FULL) == []


def test_a_sent_hello_is_shown_as_it_was_sent(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    [hello] = notices.hand_out(NoticeDetail.FULL)
    notices.record([NoticeResult(id=hello.id, outcome=NoticeOutcome.SENT, message_id="1")])
    notices.remove_recipient(MICK)
    assert notices.history(NoticeDetail.FULL)[0].content == hello.content


def test_a_hello_that_waits_too_long_counts_even_with_media_messages_off(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    bot_people.approve(MICK)
    assert notices.oldest_waiting(NoticeDetail.OFF) is not None


def test_only_an_approved_person_can_turn_messages_on(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    bot_people.seen(MICK, "mick", "Mick")
    with pytest.raises(RecipientNotApprovedError):
        notices.add_recipient(MICK)
    bot_people.approve(MICK)
    notices.add_recipient(MICK)
    assert notices.recipient_count() == 1


def test_removing_a_person_stops_their_messages(
    bot_people: BotPeopleStore, notices: NoticeStore
) -> None:
    for person in (MICK, SAM):
        bot_people.seen(person, f"user{person}", "User")
        bot_people.approve(person)
        notices.add_recipient(person)
    notices.add_test()
    bot_people.remove(MICK)
    assert [p.discord_user_id for p in bot_people.list_people()] == [SAM]
    assert notices.recipient_count() == 1
    assert {n.recipient_id for n in notices.hand_out(NoticeDetail.FULL)} == {SAM}
    assert bot_people.seen(MICK, "mick", "Mick").state is BotPersonState.WAITING


@pytest.mark.parametrize("action", ["approve", "remove"])
def test_an_unknown_person_is_refused(bot_people: BotPeopleStore, action: str) -> None:
    with pytest.raises(BotPersonNotFoundError):
        getattr(bot_people, action)(MICK)


def test_people_with_messages_on_are_approved_when_the_list_is_first_made(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "jobs.db")
    jobs = JobStore(db_path=path)
    notices = NoticeStore(jobs, NotificationStore(jobs))
    with jobs.transaction() as cur:
        cur.execute("INSERT INTO notice_recipient VALUES (?, ?)", (MICK, "2026-01-01T00:00:00"))
    [person] = BotPeopleStore(jobs, notices).list_people()
    assert (person.discord_user_id, person.state) == (MICK, BotPersonState.APPROVED)
    assert person.last_seen_at is None
    assert notices.hand_out(NoticeDetail.FULL) == []


def test_a_restart_approves_nobody_again(tmp_path: Path) -> None:
    path = str(tmp_path / "jobs.db")
    jobs = JobStore(db_path=path)
    people = BotPeopleStore(jobs, NoticeStore(jobs, NotificationStore(jobs)))
    people.seen(MICK, "mick", "Mick")
    again = JobStore(db_path=path)
    [person] = BotPeopleStore(again, NoticeStore(again, NotificationStore(again))).list_people()
    assert person.state is BotPersonState.WAITING


class TestRoutes:
    def test_the_whole_round(self, app_client: TestClient, notices: NoticeStore) -> None:
        seen = app_client.put(f"{PEOPLE}/{MICK}", json=NAMES)
        assert (seen.status_code, seen.json()["state"]) == (200, "waiting")
        refused = app_client.put(f"/api/v1/notices/recipients/{MICK}")
        assert refused.status_code == 403
        assert app_client.post(f"{PEOPLE}/{MICK}/approve").json()["state"] == "approved"
        assert app_client.put(f"/api/v1/notices/recipients/{MICK}").status_code == 204
        [message] = app_client.get("/api/v1/notices").json()["notices"]
        assert message["content"].startswith(WELCOME_MESSAGE)
        assert message["state"] == NoticeState.WAITING
        assert app_client.delete(f"{PEOPLE}/{MICK}").status_code == 204
        assert app_client.get(PEOPLE).json() == {"people": []}
        assert notices.recipient_count() == 0

    @pytest.mark.parametrize("method", ["post", "delete"])
    def test_an_unknown_person_is_a_404(self, app_client: TestClient, method: str) -> None:
        path = f"{PEOPLE}/{MICK}" + ("/approve" if method == "post" else "")
        assert app_client.request(method, path).status_code == 404

    def test_a_key_and_a_numeric_id_are_needed(self, app_client: TestClient) -> None:
        assert app_client.put(f"{PEOPLE}/mick", json=NAMES).status_code == 422
        app_client.headers.pop("X-API-Key", None)
        assert app_client.get(PEOPLE).status_code in {401, 403}
        assert app_client.post(f"{PEOPLE}/{MICK}/approve").status_code in {401, 403}

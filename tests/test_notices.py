"""Media-ready messages: wording, grouping, delivery tracking, warnings, routes."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from medialab_contracts import (
    MediaType,
    NoticeDetail,
    NoticeOutcome,
    NoticeResult,
    NoticeState,
    NoticeWarning,
    PendingNotice,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services.notices import STARTUP_GRACE, notice_warnings
from medialab_orchestrator.services.notify import (
    MESSAGE_MAX_LENGTH,
    TEST_MESSAGE,
    Arrival,
    media_message,
)
from medialab_orchestrator.store import JobStatus, JobStore, PipelineJob
from medialab_orchestrator.store.bot_people import BotPeopleStore
from medialab_orchestrator.store.notices import (
    SENT_RETENTION,
    NoticeNotFailedError,
    NoticeNotFoundError,
    NoticeStore,
)
from medialab_orchestrator.store.notifications import NotificationStore

MICK = "100000000000000001"
FRIEND = "100000000000000002"
TITLE = "Stick"
DISCREET_TEXT = "Check web UI for new media"
OVERDUE_MINUTES = 60
PENDING = "/api/v1/notices/pending"


@pytest.fixture(autouse=True)
def _settings(mocker) -> None:
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)
    mocker.patch.object(config, "notice_overdue_minutes", OVERDUE_MINUTES)


def _approve(people: BotPeopleStore, notices: NoticeStore) -> None:
    """MICK and FRIEND may use the bot, with their hello already gone."""
    for person in (MICK, FRIEND):
        people.seen(person, f"user{person}", "User")
        people.approve(person)
        notices.remove_recipient(person)
    with notices._jobs.transaction() as cur:
        cur.execute("DELETE FROM notice_message")


@pytest.fixture(autouse=True)
def _approved(bot_people: BotPeopleStore, notices: NoticeStore) -> None:
    _approve(bot_people, notices)


def _job(
    store: JobStore,
    *,
    title: str | None = TITLE,
    media_type: MediaType = MediaType.SHOW,
    season: int | None = 2,
    episode: int | None = 3,
) -> PipelineJob:
    job = store.create_job(
        release_name="Some.Release.1080p",
        media_type=media_type,
        tmdb_id=1,
        season=season,
        episode=episode,
        status=JobStatus.SCAN,
    )
    return store.update_job(job.id, resolved_title=title)


def _finish(store: JobStore, notices: NoticeStore, detail=NoticeDetail.FULL, **fields) -> str:
    return notices.finish_job(_job(store, **fields).id, detail).id


def _report(notices: NoticeStore, notice: PendingNotice, outcome: NoticeOutcome) -> None:
    error = "" if outcome is NoticeOutcome.SENT else "connection reset"
    notices.record([NoticeResult(id=notice.id, outcome=outcome, message_id="77", error=error)])


class TestWording:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({}, "Stick Season 2 Episode 3 is ready to watch"),
            ({"episode": None}, "Stick Season 2 is ready to watch"),
            ({"season": None, "episode": None}, "Stick is ready to watch"),
            (
                {
                    "title": "Dune",
                    "media_type": MediaType.MOVIE,
                    "season": None,
                    "episode": None,
                },
                "Dune is ready to watch",
            ),
            ({"title": None}, "Some.Release.1080p Season 2 Episode 3 is ready to watch"),
        ],
    )
    def test_full(self, store, notices, fields, expected):
        notices.add_recipient(MICK)
        _finish(store, notices, **fields)
        assert [n.content for n in notices.hand_out(NoticeDetail.FULL)] == [expected]

    def test_discreet_never_names_the_title(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices)
        _finish(store, notices, episode=4)
        assert [n.content for n in notices.hand_out(NoticeDetail.DISCREET)] == [DISCREET_TEXT]

    @pytest.mark.parametrize("arrival", Arrival)
    def test_how_it_arrived_shows_only_with_titles(self, store, notices, arrival):
        notices.add_recipient(MICK)
        notices.finish_job(_job(store).id, NoticeDetail.FULL, arrival)
        [full] = notices.hand_out(NoticeDetail.FULL)
        assert full.content == f"Stick Season 2 Episode 3 {arrival.value}"
        assert notices.hand_out(NoticeDetail.DISCREET)[0].content == DISCREET_TEXT

    def test_turning_the_detail_down_rewords_a_message_already_handed_out(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices)
        full = notices.hand_out(NoticeDetail.FULL)[0]
        discreet = notices.hand_out(NoticeDetail.DISCREET)[0]
        assert discreet.content == DISCREET_TEXT
        assert discreet.nonce != full.nonce

    def test_a_long_list_fits_and_says_how_many_are_missing(self):
        lines = [f"Show {n} Season 1 Episode {n} is ready to watch" for n in range(200)]
        message = media_message(lines, NoticeDetail.FULL)
        shown = message.count("is ready to watch")
        assert len(message) <= MESSAGE_MAX_LENGTH
        assert message.endswith(f"and {len(lines) - shown} more, see the web UI")


class TestStoring:
    def test_everyone_signed_up_gets_one(self, store, notices):
        notices.add_recipient(MICK)
        notices.add_recipient(MICK)
        notices.add_recipient(FRIEND)
        _finish(store, notices)
        assert sorted(n.recipient_id for n in notices.hand_out(NoticeDetail.FULL)) == [MICK, FRIEND]

    def test_a_job_finished_twice_is_told_once(self, store, notices):
        notices.add_recipient(MICK)
        job_id = _finish(store, notices)
        _report(notices, notices.hand_out(NoticeDetail.FULL)[0], NoticeOutcome.SENT)
        notices.finish_job(job_id, NoticeDetail.FULL)
        assert notices.hand_out(NoticeDetail.FULL) == []

    def test_off_stores_nothing(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices, detail=NoticeDetail.OFF)
        assert notices.hand_out(NoticeDetail.FULL) == []

    def test_a_job_cannot_finish_without_its_message(self, store, notices, mocker):
        notices.add_recipient(MICK)
        job = _job(store)
        mocker.patch.object(notices, "_add_line", side_effect=RuntimeError("disk full"))
        with pytest.raises(RuntimeError):
            notices.finish_job(job.id, NoticeDetail.FULL)
        assert store.get_job_by_id(job.id).status is JobStatus.SCAN

    def test_waiting_messages_survive_a_restart(self, tmp_path: Path):
        db = str(tmp_path / "jobs.db")
        store = JobStore(db_path=db)
        notices = NoticeStore(store, NotificationStore(store))
        _approve(BotPeopleStore(store, notices), notices)
        notices.add_recipient(MICK)
        _finish(store, notices)
        before = notices.hand_out(NoticeDetail.FULL)
        assert before
        again = JobStore(db_path=db)
        assert NoticeStore(again, NotificationStore(again)).hand_out(NoticeDetail.FULL) == before


class TestDelivery:
    @pytest.fixture(autouse=True)
    def _signed_up(self, notices: NoticeStore) -> None:
        notices.add_recipient(MICK)

    def test_downloads_that_finish_together_are_one_message(self, store, notices):
        _finish(store, notices, season=3, episode=None)
        _finish(store, notices, season=4, episode=None)
        pending = notices.hand_out(NoticeDetail.FULL)
        assert [n.content for n in pending] == [
            "Stick Season 3 is ready to watch\nStick Season 4 is ready to watch"
        ]

    def test_unconfirmed_goes_out_again_unchanged(self, store, notices):
        """The bot stopped between sending and reporting."""
        _finish(store, notices)
        first = notices.hand_out(NoticeDetail.FULL)
        _finish(store, notices, season=4, episode=None)
        again = notices.hand_out(NoticeDetail.FULL)
        assert again[0] == first[0]
        assert [n.content for n in again[1:]] == ["Stick Season 4 is ready to watch"]

    def test_sent_is_recorded_and_not_sent_again(self, store, notices):
        _finish(store, notices)
        _report(notices, notices.hand_out(NoticeDetail.FULL)[0], NoticeOutcome.SENT)
        assert notices.hand_out(NoticeDetail.FULL) == []
        view = notices.history(NoticeDetail.FULL)[0]
        assert (view.state, view.attempts, view.last_error) == (NoticeState.SENT, 1, "")
        assert view.sent_at is not None

    def test_an_outage_becomes_one_catch_up_message(self, store, notices):
        _finish(store, notices, season=3, episode=None)
        first = notices.hand_out(NoticeDetail.FULL)[0]
        _report(notices, first, NoticeOutcome.RETRY)
        _finish(store, notices, season=4, episode=None)
        pending = notices.hand_out(NoticeDetail.FULL)
        assert [n.content.count("is ready to watch") for n in pending] == [2]
        assert pending[0].nonce != first.nonce, "Discord would drop the new line as a repeat"

    def test_discreet_still_announces_what_finished_during_an_outage(self, store, notices):
        """The wording is the same, so only the nonce tells Discord it is new."""
        _finish(store, notices, episode=3)
        first = notices.hand_out(NoticeDetail.DISCREET)[0]
        _report(notices, first, NoticeOutcome.RETRY)
        _finish(store, notices, episode=4)
        again = notices.hand_out(NoticeDetail.DISCREET)[0]
        assert again.content == first.content
        assert again.nonce != first.nonce

    def test_history_hides_titles_once_the_detail_is_turned_down(self, store, notices):
        _finish(store, notices)
        _report(notices, notices.hand_out(NoticeDetail.FULL)[0], NoticeOutcome.SENT)
        assert [v.content for v in notices.history(NoticeDetail.DISCREET)] == [DISCREET_TEXT]

    def test_try_again_keeps_waiting_with_its_reason(self, store, notices):
        _finish(store, notices)
        first = notices.hand_out(NoticeDetail.FULL)[0]
        _report(notices, first, NoticeOutcome.RETRY)
        view = notices.history(NoticeDetail.FULL)[0]
        assert (view.state, view.attempts) == (NoticeState.WAITING, 1)
        assert view.last_error == "connection reset"
        assert notices.hand_out(NoticeDetail.FULL) == [first]

    @pytest.mark.parametrize("late", list(NoticeOutcome))
    def test_a_repeated_report_changes_nothing(self, store, notices, late):
        _finish(store, notices)
        notice = notices.hand_out(NoticeDetail.FULL)[0]
        _report(notices, notice, NoticeOutcome.SENT)
        before = notices.history(NoticeDetail.FULL)
        _report(notices, notice, late)
        assert notices.history(NoticeDetail.FULL) == before

    def test_failed_waits_for_send_again(self, store, notices):
        _finish(store, notices)
        notice = notices.hand_out(NoticeDetail.FULL)[0]
        _report(notices, notice, NoticeOutcome.FAILED)
        assert notices.hand_out(NoticeDetail.FULL) == []
        assert notices.history(NoticeDetail.FULL)[0].state is NoticeState.FAILED
        notices.retry(notice.id)
        assert [n.id for n in notices.hand_out(NoticeDetail.FULL)] == [notice.id]

    def test_only_a_failed_message_can_be_sent_again(self, store, notices):
        _finish(store, notices)
        with pytest.raises(NoticeNotFailedError):
            notices.retry(notices.hand_out(NoticeDetail.FULL)[0].id)
        with pytest.raises(NoticeNotFoundError):
            notices.retry(999)

    def test_off_holds_messages_and_on_again_sends_them(self, store, notices):
        _finish(store, notices)
        assert notices.hand_out(NoticeDetail.OFF) == []
        assert len(notices.hand_out(NoticeDetail.FULL)) == 1

    def test_a_test_message_goes_out_even_when_off(self, notices):
        assert notices.add_test() == 1
        assert [n.content for n in notices.hand_out(NoticeDetail.OFF)] == [TEST_MESSAGE]

    def test_turning_off_discards_what_did_not_arrive(self, store, notices):
        _finish(store, notices)
        notices.remove_recipient(MICK)
        assert notices.hand_out(NoticeDetail.FULL) == []
        assert notices.history(NoticeDetail.FULL) == []

    def test_only_sent_messages_are_cleaned_up(self, store, notices):
        for episode, outcome in enumerate((NoticeOutcome.SENT, NoticeOutcome.FAILED), start=1):
            _finish(store, notices, episode=episode)
            _report(notices, notices.hand_out(NoticeDetail.FULL)[0], outcome)
        _finish(store, notices, episode=9)
        long_ago = (datetime.now(UTC) - SENT_RETENTION - timedelta(days=1)).isoformat()
        with store.transaction() as cur:
            cur.execute(
                "UPDATE notice_message SET created_at = ?, waiting_since = ?", (long_ago,) * 2
            )
            cur.execute(
                "UPDATE notice_message SET sent_at = ? WHERE sent_at IS NOT NULL", (long_ago,)
            )
        notices.hand_out(NoticeDetail.FULL)
        states = [view.state for view in notices.history(NoticeDetail.FULL)]
        assert states == [NoticeState.WAITING, NoticeState.FAILED]


class TestWarnings:
    LATER = timedelta(minutes=OVERDUE_MINUTES + 1)

    def _after(self, notices: NoticeStore, wait: timedelta) -> list[NoticeWarning]:
        now = datetime.now(UTC)
        return notice_warnings(notices, now=now + wait, started_at=now - timedelta(days=1))

    def test_all_well(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices)
        notices.hand_out(NoticeDetail.FULL)
        assert self._after(notices, timedelta(minutes=1)) == []

    def test_nobody_signed_up_expects_no_bot(self, notices):
        assert self._after(notices, self.LATER) == []

    def test_silent_bot_and_overdue_message(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices)
        notices.hand_out(NoticeDetail.FULL)
        assert self._after(notices, self.LATER) == [
            NoticeWarning.OVERDUE,
            NoticeWarning.BOT_SILENT,
        ]

    def test_failed(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices)
        _report(notices, notices.hand_out(NoticeDetail.FULL)[0], NoticeOutcome.FAILED)
        assert self._after(notices, timedelta(0)) == [NoticeWarning.FAILED]

    def test_a_restart_gives_a_short_grace_only(self, store, notices):
        notices.add_recipient(MICK)
        _finish(store, notices)
        notices.hand_out(NoticeDetail.FULL)
        just_started = datetime.now(UTC) + self.LATER
        assert notice_warnings(notices, now=just_started, started_at=just_started) == []
        settled = just_started + STARTUP_GRACE + timedelta(seconds=1)
        assert notice_warnings(notices, now=settled, started_at=just_started) == [
            NoticeWarning.OVERDUE,
            NoticeWarning.BOT_SILENT,
        ]

    def test_messages_off_expects_nothing(self, store, notices, mocker):
        notices.add_recipient(MICK)
        _finish(store, notices)
        notices.hand_out(NoticeDetail.FULL)
        mocker.patch.object(config, "media_notice_detail", NoticeDetail.OFF)
        assert self._after(notices, self.LATER) == []


class TestRoutes:
    def test_sign_up_collect_report_and_look_back(self, app_client: TestClient, store, notices):
        assert app_client.put(f"/api/v1/notices/recipients/{MICK}").status_code == 204
        _finish(store, notices)
        pending = app_client.get(PENDING).json()["notices"]
        assert [n["recipient_id"] for n in pending] == [MICK]
        body = {"results": [{"id": pending[0]["id"], "outcome": "failed", "error": "blocked"}]}
        assert app_client.post("/api/v1/notices/results", json=body).status_code == 204
        history = app_client.get("/api/v1/notices").json()
        assert (history["detail"], history["recipients"]) == ("full", 1)
        assert history["warnings"] == ["failed"]
        assert history["notices"][0]["last_error"] == "blocked"
        assert app_client.get("/api/v1/health").json()["notice_warnings"] == ["failed"]
        assert app_client.post(f"/api/v1/notices/{pending[0]['id']}/retry").status_code == 204
        assert app_client.delete(f"/api/v1/notices/recipients/{MICK}").status_code == 204
        assert app_client.get(PENDING).json()["notices"] == []

    def test_refusals(self, app_client: TestClient, notices):
        assert app_client.post("/api/v1/notices/test").status_code == 409
        assert app_client.post("/api/v1/notices/5/retry").status_code == 404
        assert app_client.put("/api/v1/notices/recipients/mick").status_code == 422
        notices.add_recipient(MICK)
        assert app_client.post("/api/v1/notices/test").status_code == 204
        waiting = app_client.get(PENDING).json()["notices"][0]["id"]
        assert app_client.post(f"/api/v1/notices/{waiting}/retry").status_code == 409

    def test_needs_the_key(self, unauthed_client: TestClient):
        assert unauthed_client.get(PENDING).status_code in (401, 403)


class TestSeason:
    """The episodes of a season are one message that is sent again with the next one."""

    @pytest.fixture(autouse=True)
    def _signed_up(self, notices: NoticeStore) -> None:
        notices.add_recipient(MICK)

    @pytest.fixture
    def ready(self, store, notices):
        def ready(episode: int | None, season: int = 6, detail=NoticeDetail.FULL) -> None:
            job = store.create_job(
                release_name="Silo", media_type=MediaType.SHOW, tmdb_id=125988, season=season,
                episode=episode,
            )  # fmt: skip
            store.update_job(job.id, resolved_title="Silo")
            notices.finish_job(job.id, detail)

        return ready

    def _out(self, notices) -> list[tuple[str, str | None]]:
        return [(n.content, n.replaces) for n in notices.hand_out(NoticeDetail.FULL)]

    def _sent(self, notices, message_id: str) -> None:
        for notice in notices.hand_out(NoticeDetail.FULL):
            notices.record(
                [NoticeResult(id=notice.id, outcome=NoticeOutcome.SENT, message_id=message_id)]
            )

    def test_the_next_episode_takes_the_place_of_the_message(self, notices, ready):
        ready(1)
        assert self._out(notices) == [("Silo Season 6 Episode 1 is ready to watch", None)]
        self._sent(notices, "11")
        ready(2)
        text = "Silo Season 6: 2 episodes are ready to watch. Just added: Episode 2"
        assert self._out(notices) == [(text, "11")]
        self._sent(notices, "22")
        assert self._out(notices) == []
        ((told, attempts),) = [(n.content, n.attempts) for n in notices.history(NoticeDetail.FULL)]
        assert (told, attempts) == (text, 1)
        ready(3)
        assert self._out(notices)[0][1] == "22"

    def test_one_that_comes_in_while_the_message_is_out(self, notices, ready):
        ready(1)
        (first,) = notices.hand_out(NoticeDetail.FULL)
        ready(2)
        (again,) = notices.hand_out(NoticeDetail.FULL)
        assert (again.content, again.nonce) == (first.content, first.nonce)
        _report(notices, first, NoticeOutcome.SENT)
        ((text, replaces),) = self._out(notices)
        assert "2 episodes" in text and replaces

    def test_a_late_repeat_of_a_report_loses_no_episode(self, notices, ready):
        ready(1)
        (first,) = notices.hand_out(NoticeDetail.FULL)
        report = NoticeResult(id=first.id, outcome=NoticeOutcome.SENT, message_id="11")
        notices.record([report])
        ready(2)
        self._out(notices)
        notices.record([report])
        assert self._out(notices)[0][1] == "11"

    def test_an_outage_keeps_what_is_to_be_replaced(self, notices, ready):
        ready(1)
        self._sent(notices, "11")
        ready(2)
        (notice,) = notices.hand_out(NoticeDetail.FULL)
        _report(notices, notice, NoticeOutcome.RETRY)
        ready(3)
        ((text, replaces),) = self._out(notices)
        assert "3 episodes" in text and replaces == "11"

    def test_after_a_day_it_is_a_new_message(self, store, notices, ready):
        ready(1)
        self._sent(notices, "11")
        long_ago = (datetime.now(UTC) - timedelta(hours=25)).isoformat(timespec="seconds")
        with store.transaction() as cur:
            cur.execute("UPDATE notice_line SET added_at = ?", (long_ago,))
        ready(2)
        assert self._out(notices) == [("Silo Season 6 Episode 2 is ready to watch", None)]

    def test_a_refused_message_is_not_opened_again(self, notices, ready):
        ready(1)
        _report(notices, notices.hand_out(NoticeDetail.FULL)[0], NoticeOutcome.FAILED)
        ready(2)
        assert self._out(notices) == [("Silo Season 6 Episode 2 is ready to watch", None)]

    def test_other_seasons_and_whole_ones_stand_by_themselves(self, notices, ready):
        ready(1)
        ready(1, season=7)
        ready(None)
        assert len(self._out(notices)) == 3

    def test_without_titles_all_of_it_is_one_message(self, notices, ready):
        ready(1, detail=NoticeDetail.DISCREET)
        ready(1, season=7, detail=NoticeDetail.DISCREET)
        assert [n.content for n in notices.hand_out(NoticeDetail.DISCREET)] == [DISCREET_TEXT]

    def test_a_database_from_before(self, tmp_path: Path):
        jobs = JobStore(str(tmp_path / "old.db"))
        with jobs.transaction() as cur:
            cur.execute("DROP TABLE IF EXISTS notice_message")
            cur.execute(
                "CREATE TABLE notice_message (id INTEGER PRIMARY KEY, recipient_id TEXT,"
                " kind TEXT, content TEXT DEFAULT '', nonce TEXT DEFAULT '', state TEXT,"
                " created_at TEXT, waiting_since TEXT, handed_out_at TEXT, sent_at TEXT,"
                " message_id TEXT, attempts INTEGER DEFAULT 0, last_error TEXT DEFAULT '')"
            )
            cur.execute(
                "INSERT INTO notice_message (recipient_id, kind, state, created_at, waiting_since)"
                " VALUES ('1', 'test', 'waiting', '2027-01-01', '2027-01-01')"
            )
        for _ in range(2):
            notices = NoticeStore(jobs, NotificationStore(jobs))
            assert [n.content for n in notices.hand_out(NoticeDetail.FULL)] == [TEST_MESSAGE]

"""Background work shares the limits of a worker service with people."""

import asyncio

import httpx
import pytest

from medialab_orchestrator.clients import pace
from medialab_orchestrator.clients.pace import SECONDS_PER_SEARCH, WAIT_SECONDS, WAITS_MAX
from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient
from medialab_orchestrator.core.errors import AppException

PICK = {"fileName": "Show.S01E01.1080p"}


@pytest.fixture
def clock(mocker):
    """Time that only goes on while something sleeps."""
    now = mocker.patch.object(pace, "monotonic", return_value=1000.0)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        now.return_value += seconds

    mocker.patch.object(asyncio, "sleep", sleep)
    return waits


@pytest.fixture
def answers():
    """A downloader that refuses so many calls first."""

    def client(refusals: int) -> tuple[TorrentDownloaderClient, list[httpx.Request]]:
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(429 if len(seen) <= refusals else 200, json=PICK)

        downloader = TorrentDownloaderClient()
        downloader._base_url = "http://downloader.test"
        downloader._transport = httpx.MockTransport(handle)
        return downloader, seen

    return client


async def _pick(client: TorrentDownloaderClient, times: int = 1, *, in_background: bool = True):
    async def work():
        if in_background:
            pace.run_in_background()
        return [await client.pick_torrent("Show", resolution="1080p") for _ in range(times)]

    return await asyncio.create_task(work())


async def test_background_work_waits_and_goes_on(clock, answers):
    client, seen = answers(WAITS_MAX)
    assert await _pick(client) == [PICK]
    assert clock == [WAIT_SECONDS] * WAITS_MAX
    assert len(seen) == WAITS_MAX + 1


async def test_it_does_not_wait_forever(clock, answers):
    client, seen = answers(100)
    with pytest.raises(AppException, match="429"):
        await _pick(client)
    assert len(seen) == WAITS_MAX + 1


async def test_a_person_is_answered_at_once(clock, answers):
    client, seen = answers(1)
    with pytest.raises(AppException):
        await _pick(client, in_background=False)
    assert await _pick(client, 3, in_background=False) == [PICK] * 3
    assert clock == [] and len(seen) == 4


async def test_a_patient_person_waits_only_when_refused(clock, answers):
    client, seen = answers(1)

    async def work():
        pace.wait_when_refused()
        return [await client.pick_torrent("Show", resolution="1080p") for _ in range(3)]

    assert await asyncio.create_task(work()) == [PICK] * 3
    assert clock == [WAIT_SECONDS] and len(seen) == 4


async def test_background_searches_are_spread_over_all_tasks(clock, answers):
    client, _ = answers(0)
    await _pick(client, 2)
    await _pick(client)
    assert clock == [SECONDS_PER_SEARCH] * 2


def test_the_waits_outlast_the_minute_of_a_limit_and_leave_people_some_searches():
    assert WAIT_SECONDS * WAITS_MAX > 60
    assert 60 / SECONDS_PER_SEARCH < 20


@pytest.mark.parametrize("loop", ["run", "run_added", "movies", "dead_copies"])
async def test_every_loop_that_searches_is_background_work(loop, mocker):
    from types import SimpleNamespace

    from medialab_orchestrator.services import dead_copies, follow, movies

    class Stop(Exception):
        pass

    seen: list[bool] = []

    def note(*_args, **_kwargs):
        seen.append(pace.is_background())
        raise Stop

    nobody = SimpleNamespace(
        _watchlist=SimpleNamespace(looking_for=note), _woken=None, check=note, tick=note
    )
    mocker.patch.object(asyncio, "sleep", note)
    mocker.patch.object(asyncio, "Event", note)
    run = {
        "run": follow.FollowPoller.run,
        "run_added": follow.FollowPoller.run_added,
        "movies": movies.MovieFollower.run,
        "dead_copies": dead_copies.DeadCopies.run,
    }[loop]
    with pytest.raises(Stop):
        await asyncio.create_task(run(nobody))
    assert seen == [True]

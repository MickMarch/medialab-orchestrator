"""What is kept, and the library list that is."""

import asyncio

import pytest
from medialab_contracts import LibraryTitle, LibraryTitlesResponse, MediaType

from medialab_orchestrator.clients.jellyfin import JellyfinClient
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import kept as kept_module
from medialab_orchestrator.services import library_list as list_module
from medialab_orchestrator.services.kept import Kept
from medialab_orchestrator.services.library_list import LibraryList

LONG = 1000.0


class Source:
    """Counts its readings; each waits for ``gate`` and can be made to fail."""

    def __init__(self) -> None:
        self.count = 0
        self.error: Exception | None = None
        self.gate = asyncio.Event()
        self.gate.set()

    async def read(self) -> int:
        self.count += 1
        found = self.count
        await self.gate.wait()
        if self.error is not None:
            raise self.error
        return found


@pytest.fixture
def source() -> Source:
    return Source()


@pytest.fixture
def clock(mocker):
    return mocker.patch.object(kept_module, "monotonic", return_value=0.0)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize("is_old_given", [False, True])
async def test_many_visits_share_one_reading(source, clock, is_old_given):
    kept = Kept("It", source.read, fresh_for=LONG, is_old_given=is_old_given)
    assert await asyncio.gather(*(kept.current() for _ in range(5))) == [1] * 5
    assert await kept.current() == 1 and source.count == 1


async def test_an_old_answer_is_given_and_read_anew_once(source, clock):
    kept = Kept("It", source.read, fresh_for=LONG, is_old_given=True)
    await kept.current()
    clock.return_value = LONG
    source.gate.clear()
    assert [await kept.current() for _ in range(3)] == [1, 1, 1]
    await _settle()
    source.gate.set()
    await _settle()
    assert (await kept.current(), source.count) == (2, 2)


async def test_without_old_answers_a_visit_waits_for_the_new_one(source, clock):
    kept = Kept("It", source.read, fresh_for=LONG)
    await kept.current()
    clock.return_value = LONG
    assert await kept.current() == 2
    kept.forget()
    assert await kept.current() == 3


@pytest.mark.parametrize("is_old_given", [False, True])
async def test_a_reading_during_a_change_is_not_kept_as_new(source, clock, is_old_given):
    kept = Kept("It", source.read, fresh_for=LONG, is_old_given=is_old_given)
    source.gate.clear()
    visit = asyncio.create_task(kept.current())
    await _settle()
    kept.forget()
    source.gate.set()
    await visit
    await kept.current()
    await _settle()
    assert await kept.current() == 2


async def test_a_failure_keeps_what_was_there(source, clock):
    kept = Kept("It", source.read, fresh_for=LONG, is_old_given=True)
    await kept.current()
    source.error = RuntimeError("down")
    kept.forget()
    await kept.renew()
    assert kept.has_failed and await kept.current() == 1
    source.error = None
    await _settle()
    await kept.renew()
    assert not kept.has_failed


async def test_a_first_reading_that_fails_is_told(source):
    source.error = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await Kept("It", source.read, fresh_for=LONG, is_old_given=True).current()


# --- the library ---


@pytest.fixture
def movies(tmp_path, mocker):
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    mocker.patch.object(config, "media_host_dir", "F:/Media")
    folder = tmp_path / "Movies"
    folder.mkdir()
    for name in ("Dune.mkv", "Heat.mkv"):
        (folder / name).write_text(name)
    return folder


@pytest.fixture
def jellyfin(jellyfin_client):
    jellyfin_client.library_titles.return_value = LibraryTitlesResponse(
        titles=[
            LibraryTitle(
                item_id=f"{n:032x}",
                media_type=MediaType.MOVIE,
                title=name,
                path=f"F:\\Media\\Movies\\{name}.mkv",
                genres=["Drama"],
                is_watched=True,
            )
            for n, name in enumerate(("Dune", "Heat"))
        ]
    )
    return jellyfin_client


def _names(response: LibraryTitlesResponse) -> list[str]:
    return [title.title for title in response.titles]


async def test_a_deleted_title_is_gone_at_once(movies, jellyfin):
    library = LibraryList(jellyfin)
    assert _names(await library.titles()) == ["Dune", "Heat"]
    (movies / "Dune.mkv").unlink()
    jellyfin.on_scan(is_deletion=True)
    jellyfin.library_titles.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    assert _names(await library.titles()) == ["Heat"]


async def test_details_are_left_out_unless_asked_for(movies, jellyfin):
    library = LibraryList(jellyfin)
    [plain, _] = (await library.titles()).titles
    [full, _] = (await library.titles(details=True)).titles
    assert (plain.genres, plain.is_watched) == ([], None)
    assert (full.genres, full.is_watched) == (["Drama"], True)
    jellyfin.library_titles.assert_awaited_once_with(details=True)


async def test_it_says_from_when_it_is_while_jellyfin_is_down(movies, jellyfin):
    library = LibraryList(jellyfin)
    assert (await library.titles()).outdated_since is None
    jellyfin.library_titles.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    library.after_scan(is_deletion=False)
    await library._kept.renew()
    answer = await library.titles()
    assert answer.outdated_since is not None and _names(answer) == ["Dune", "Heat"]


async def test_it_is_read_at_the_start_and_after_every_change(movies, jellyfin, mocker):
    mocker.patch.object(list_module, "READ_AFTER_A_CHANGE", (0.0, 0.0))
    library = LibraryList(jellyfin)
    running = asyncio.create_task(library.run())

    async def reach(count: int) -> None:
        while jellyfin.library_titles.await_count < count:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert jellyfin.library_titles.await_count == count

    await asyncio.wait_for(reach(1), timeout=2)
    library.after_scan(is_deletion=False)
    await asyncio.wait_for(reach(3), timeout=2)
    running.cancel()


@pytest.mark.parametrize(
    ("update", "is_deletion"), [({}, False), ({"update_type": "Deleted"}, True)]
)
@pytest.mark.parametrize("error", [None, AppException(status_code=502, code="X", detail="down")])
async def test_every_scan_tells_the_list(mocker, update, is_deletion, error):
    client = JellyfinClient()
    mocker.patch.object(client, "post", side_effect=error)
    client.on_scan = mocker.Mock()
    try:
        await client.scan(path="F:/x", **update)
    except AppException as exc:
        assert exc is error
    client.on_scan.assert_called_with(is_deletion=is_deletion)


@pytest.fixture
def slow_look(mocker):
    """The look at the disk waits for the gate."""
    gate, real = asyncio.Event(), list_module.titles_still_there

    async def look(titles):
        await gate.wait()
        return await real(titles)

    gate.set()
    mocker.patch.object(list_module, "titles_still_there", look)
    return gate


@pytest.mark.parametrize("is_scanned_again", [False, True])
async def test_visits_during_the_look_do_not_show_what_was_deleted(
    movies, jellyfin, slow_look, is_scanned_again
):
    library = LibraryList(jellyfin)
    await library.titles()
    jellyfin.library_titles.side_effect = RuntimeError("down")
    slow_look.clear()
    (movies / "Dune.mkv").unlink()
    library.after_scan(is_deletion=True)
    visits = [asyncio.create_task(library.titles()) for _ in range(2)]
    await _settle()
    if is_scanned_again:
        library.after_scan(is_deletion=False)
    slow_look.set()
    assert [_names(answer) for answer in await asyncio.gather(*visits)] == [["Heat"]] * 2
    assert _names(await library.titles()) == ["Heat"]


async def test_a_deletion_during_the_first_reading_counts(movies, jellyfin):
    library = LibraryList(jellyfin)
    found = jellyfin.library_titles.return_value

    async def read(**_):
        return found

    real = library._read

    async def read_then_delete():
        reading = await real()
        (movies / "Dune.mkv").unlink(missing_ok=True)
        library.after_scan(is_deletion=True)
        library._kept._read = real
        return reading

    jellyfin.library_titles.side_effect = read
    library._kept._read = read_then_delete
    assert _names(await library.titles()) == ["Heat"]


async def test_a_folder_that_cannot_be_read_is_looked_at_again(movies, jellyfin, mocker):
    library = LibraryList(jellyfin)
    await library.titles()
    jellyfin.library_titles.side_effect = RuntimeError("down")
    (movies / "Dune.mkv").unlink()
    library.after_scan(is_deletion=True)
    broken = mocker.patch.object(list_module, "titles_still_there", side_effect=OSError)
    assert _names(await library.titles()) == ["Dune", "Heat"]
    mocker.stop(broken)
    assert _names(await library.titles()) == ["Heat"]


async def test_after_a_failure_it_is_read_until_it_works(movies, jellyfin, mocker):
    mocker.patch.object(list_module, "RETRY_SECONDS", 0.01)
    good = jellyfin.library_titles.return_value
    jellyfin.library_titles.side_effect = [RuntimeError("down"), RuntimeError("down"), good]
    library = LibraryList(jellyfin)
    running = asyncio.create_task(library.run())
    while jellyfin.library_titles.await_count < 3:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert jellyfin.library_titles.await_count == 3
    assert (await library.titles()).outdated_since is None
    running.cancel()

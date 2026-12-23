"""Running and undoing Tidy names against a library on disk and a Jellyfin that
only knows what it finds there."""

import asyncio
import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from medialab_contracts import (
    LibraryFile,
    LibraryFilesResponse,
    LibraryListingResponse,
    LibraryTitle,
    MediaType,
    PlayState,
    PlayStatesResponse,
    PlayStatesRestoreResult,
    TidyRunRequest,
    TidyState,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import tidy as tidy_module
from medialab_orchestrator.services import tidy_moves
from medialab_orchestrator.services.tidy import TidyService, newest
from medialab_orchestrator.store import JobStatus
from medialab_orchestrator.store.tidy import TidyStore

DUNE, HEAT = "Dune (2021) [tmdbid-438631]", "Heat (1995) [tmdbid-949]"
KNOWN = {"Dune": (438631, 2021), "Heat": (949, 1995)}
ANNA = "a" * 32
HALFWAY = PlayState(
    user_id=ANNA, position_ticks=53, last_played_at=datetime(2026, 12, 20, tzinfo=UTC)
)


class Jellyfin:
    """Lists the movies on disk. An item's id comes from its folder, so that a
    rename gives it a new one, and a copy in its own folder is an item of its own."""

    def __init__(self, media: Path) -> None:
        self.movies = media / "Movies"
        self.states: dict[str, list[PlayState]] = {}
        self.told: list[str] = []
        self.blind = False
        self.playing = False

    @staticmethod
    def item_id(folder: Path) -> str:
        return hashlib.md5(str(folder).encode()).hexdigest()

    async def library_files_of_all(self) -> LibraryListingResponse:
        titles = []
        for folder in sorted(p for p in self.movies.glob("*") if p.is_dir()):
            videos = sorted(folder.glob("*.mkv"))
            name = re.split(r"[ .]", folder.name)[0]
            if not videos or name not in KNOWN or (self.blind and "tmdbid" in folder.name):
                continue
            tmdb_id, year = KNOWN[name]
            title = LibraryTitle(
                item_id=self.item_id(folder),
                media_type=MediaType.MOVIE,
                title=name,
                year=year,
                tmdb_id=tmdb_id,
                path=str(videos[0]),
            )
            files = [LibraryFile(path=str(v), resolution="1080p") for v in videos]
            titles.append(LibraryFilesResponse(title=title, files=files))
        return LibraryListingResponse(titles=titles)

    async def play_states(self, item_id: str) -> PlayStatesResponse:
        return PlayStatesResponse(playing=self.playing, states=self.states.get(item_id, []))

    async def restore_play_states(self, item_id, states) -> PlayStatesRestoreResult:
        before = self.states.get(item_id, [])
        self.states[item_id] = newest([*before, *states])
        restored = 0 if self.states[item_id] == before else len(states)
        return PlayStatesRestoreResult(restored=restored)

    async def scan(self, *, path: str, update_type: str = "Created") -> None:
        self.told.append(path)


@pytest.fixture
def media(tmp_path: Path, mocker):
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    mocker.patch.object(config, "media_host_dir", str(tmp_path))
    mocker.patch.object(tidy_module, "CHECK_INTERVAL_SECONDS", 0.001)
    mocker.patch.object(tidy_module, "CHECK_LIMIT_SECONDS", 0.003)
    (tmp_path / "Movies").mkdir()
    (tmp_path / "Shows").mkdir()
    return tmp_path


@pytest.fixture
def jellyfin(media):
    return Jellyfin(media)


@pytest.fixture
def service(store, torrent_client, jellyfin):
    torrent_client.transfers.return_value = {"data": []}
    return _service(store, torrent_client, jellyfin)


def _service(store, torrent_client, jellyfin) -> TidyService:
    return TidyService(
        jobs=store,
        store=TidyStore(store),
        torrent_client=torrent_client,
        jellyfin_client=jellyfin,
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _files(media: Path) -> dict[str, str]:
    found = (p for p in media.rglob("*") if p.is_file())
    return {p.relative_to(media / "Movies").as_posix(): p.read_text() for p in found}


def _library(media: Path) -> dict[str, str]:
    movies = media / "Movies"
    _write(movies / "Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.mkv", "dune")
    _write(movies / "Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.en.srt", "words")
    _write(movies / "Heat (1995)/Heat (1995).mkv", "heat")
    return _files(media)


async def _all(service: TidyService) -> None:
    prints = [t.fingerprint for t in (await service.preview()).titles if not t.left_alone]
    await service.start(TidyRunRequest(fingerprints=prints))
    await service._task


def _states(service: TidyService) -> list[TidyState]:
    return [title.state for title in service.last_run().titles]


async def test_rename_then_undo(media, service, jellyfin):
    before = _library(media)
    await _all(service)
    assert _files(media) == {
        f"{DUNE}/{DUNE} - 1080p.mkv": "dune",
        f"{DUNE}/{DUNE} - 1080p.en.srt": "words",
        f"{HEAT}/{HEAT} - 1080p.mkv": "heat",
    }
    assert sorted(p.name for p in (media / "Movies").iterdir()) == [DUNE, HEAT]
    assert _states(service) == [TidyState.DONE] * 2 and not service.last_run().stopped
    assert (await service.preview()).titles == []
    assert str(media / "Movies" / DUNE) in jellyfin.told
    await service.undo()
    await service._task
    assert _files(media) == before
    assert _states(service) == [TidyState.UNDONE] * 2


async def test_only_the_chosen_title_is_renamed(media, service):
    _library(media)
    heat = next(t for t in (await service.preview()).titles if t.title == "Heat")
    await service.start(TidyRunRequest(fingerprints=[heat.fingerprint]))
    await service._task
    assert "Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.mkv" in _files(media)


async def test_positions_survive_renaming_and_undoing(media, service, jellyfin):
    _library(media)
    old, new = (jellyfin.item_id(media / "Movies" / n) for n in ("Dune.2021.1080p-GRP", DUNE))
    jellyfin.states[old] = [HALFWAY]
    await _all(service)
    assert jellyfin.states[new] == [HALFWAY]
    later = HALFWAY.model_copy(
        update={"position_ticks": 90, "last_played_at": datetime(2026, 12, 21, tzinfo=UTC)}
    )
    jellyfin.states[new] = [later]
    await service.undo()
    await service._task
    assert jellyfin.states[old] == [later]


async def test_joined_copies_keep_the_position_of_the_one_watched(media, service, jellyfin):
    movies = media / "Movies"
    _write(movies / "Dune.2021.2160p/Dune.2021.2160p.mkv", "big")
    _write(movies / DUNE / f"{DUNE} - 1080p.mkv", "small")
    before = _files(media)
    jellyfin.states[jellyfin.item_id(movies / "Dune.2021.2160p")] = [HALFWAY]
    await _all(service)
    assert _files(media) == {
        f"{DUNE}/{DUNE} - 1080p.mkv": "small",
        f"{DUNE}/{DUNE} - 2160p.mkv": "big",
    }
    assert jellyfin.states[jellyfin.item_id(movies / DUNE)] == [HALFWAY]
    await service.undo()
    await service._task
    assert _files(media) == before


async def test_jobs_follow_and_joined_copies_stay_apart(media, service, store):
    movies = media / "Movies"
    big = _write(movies / "Dune.2021.2160p/Dune.2021.2160p.mkv", "big")
    small = _write(movies / DUNE / f"{DUNE} - 1080p.mkv", "small")
    jobs = {}
    for name, folder in (("big", big.parent), ("small", small.parent)):
        job = store.create_job(
            torrent_hash=name[0] * 40, release_name=name, media_type=MediaType.MOVIE, tmdb_id=1
        )
        jobs[name] = store.update_job(job.id, status=JobStatus.DONE, dest_path=str(folder)).id
    await _all(service)
    placed = {n: store.get_job_by_id(i).placed_paths for n, i in jobs.items()}
    new = movies / DUNE / f"{DUNE} - 2160p.mkv"
    assert placed == {"big": [str(new)], "small": [str(small)]}
    assert store.get_job_by_id(jobs["big"]).dest_path == str(movies / DUNE)
    await service.undo()
    await service._task
    job = store.get_job_by_id(jobs["big"])
    assert (job.placed_paths, job.dest_path) == ([str(big)], str(big.parent))


async def test_the_run_stops_when_jellyfin_does_not_follow(media, service, jellyfin):
    before = _library(media)
    jellyfin.blind = True
    await _all(service)
    run = service.last_run()
    # Only the first title was tried.
    assert _states(service) == [TidyState.CHECKING, TidyState.WAITING]
    assert "Dune" in run.stopped and not run.running
    # A new run would lose what is needed to finish this one.
    with pytest.raises(AppException) as error:
        await service.start(TidyRunRequest(fingerprints=["x"]))
    assert error.value.detail == tidy_module.UNFINISHED_RUN
    await service.undo()
    await service._task
    assert _files(media) == before


async def test_a_stopped_run_can_be_continued(media, service, jellyfin):
    _library(media)
    jellyfin.blind = True
    await _all(service)
    jellyfin.blind = False
    await service.resume()
    await service._task
    assert _states(service) == [TidyState.DONE] * 2 and not service.last_run().stopped


@pytest.mark.parametrize("undoing", [False, True])
@pytest.mark.parametrize("at", range(3))
async def test_a_crash_between_moves_is_finished_after_a_restart(
    media, store, torrent_client, jellyfin, service, monkeypatch, at, undoing
):
    before = _library(media)
    if undoing:
        await _all(service)
    after = _files(media)

    class Crash(BaseException):
        pass

    calls, real = [], tidy_moves._move

    def move(old, new):
        calls.append(old)
        if len(calls) == at + 1:
            raise Crash
        real(old, new)

    monkeypatch.setattr(tidy_moves, "_move", move)
    with pytest.raises(Crash):
        if undoing:
            await service.undo()
            await service._task
        else:
            await _all(service)
    monkeypatch.setattr(tidy_moves, "_move", real)
    assert sorted(_files(media).values()) == sorted(before.values())
    again = _service(store, torrent_client, jellyfin)
    assert not again.last_run().running
    await again.resume()
    await again._task
    assert not again.last_run().stopped
    if undoing:
        assert _files(media) == before != after
    else:
        assert set(_files(media)) == {
            f"{DUNE}/{DUNE} - 1080p.mkv",
            f"{DUNE}/{DUNE} - 1080p.en.srt",
            f"{HEAT}/{HEAT} - 1080p.mkv",
        }


async def test_a_file_in_use_puts_the_title_back_and_the_rest_goes_on(media, service, monkeypatch):
    _library(media)
    real = Path.rename

    def rename(self, new):
        if self.name == "Dune.2021.1080p-GRP.mkv":
            raise PermissionError(13, "in use")
        return real(self, new)

    monkeypatch.setattr(Path, "rename", rename)
    await _all(service)
    assert _states(service) == [TidyState.SKIPPED, TidyState.DONE]
    assert {n for n in _files(media) if n.startswith("Dune")} == {
        "Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.mkv",
        "Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.en.srt",
    }


async def test_a_name_taken_since_is_never_replaced(media, service):
    _library(media)
    preview = await service.preview()
    dune = next(t for t in preview.titles if t.title == "Dune")
    await service.start(TidyRunRequest(fingerprints=[dune.fingerprint]))
    theirs = _write(media / "Movies" / DUNE / f"{DUNE} - 1080p.mkv", "theirs")
    await service._task
    assert theirs.read_text() == "theirs"
    assert "dune" in _files(media).values()


async def test_a_watched_title_is_skipped(media, service, jellyfin):
    before = _library(media)
    jellyfin.playing = True
    await _all(service)
    assert _files(media) == before
    assert {t.detail for t in service.last_run().titles} == {tidy_module.BEING_WATCHED}


async def test_a_torrent_keeps_its_title_as_it_is(media, service, torrent_client):
    _library(media)
    path = str(media / "Movies" / "Heat (1995)")
    torrent_client.transfers.return_value = {"data": [{"content_path": path}]}
    heat = next(t for t in (await service.preview()).titles if t.title == "Heat")
    assert (heat.left_alone, heat.moves) == (tidy_module.IN_TORRENT, [])


async def test_a_changed_library_and_a_second_run_are_refused(media, service, jellyfin):
    _library(media)
    prints = [t.fingerprint for t in (await service.preview()).titles]
    _write(media / "Movies/Heat (1995)/new.srt", "x")
    with pytest.raises(AppException) as error:
        await service.start(TidyRunRequest(fingerprints=prints))
    assert error.value.detail == tidy_module.CHANGED
    assert service.last_run() is None
    prints = [t.fingerprint for t in (await service.preview()).titles]
    await service.start(TidyRunRequest(fingerprints=prints))
    with pytest.raises(AppException) as error:
        await service.undo()
    assert error.value.detail == tidy_module.RUNNING
    await service._task


async def test_nothing_to_undo_or_continue(service):
    for action in (service.undo, service.resume):
        with pytest.raises(AppException) as error:
            await action()
        assert error.value.code is ErrorCode.INVALID_INPUT


async def test_shutting_down_leaves_a_run_that_can_go_on(media, service, jellyfin, monkeypatch):
    _library(media)
    jellyfin.blind = True
    monkeypatch.setattr(tidy_module, "CHECK_INTERVAL_SECONDS", 60)
    prints = [t.fingerprint for t in (await service.preview()).titles]
    await service.start(TidyRunRequest(fingerprints=prints))
    while TidyState.CHECKING not in _states(service):
        await asyncio.sleep(0.01)
    await service.stop()
    assert not service.is_running
    jellyfin.blind = False
    await service.resume()
    await service._task
    assert _states(service) == [TidyState.DONE] * 2


def test_moves_through_each_others_names(tmp_path):
    a, b, c = (tmp_path / "x" / n for n in "abc")
    _write(a, "1")
    _write(b, "2")
    ordered = tidy_moves.in_order([(a, b), (b, c)])
    assert ordered == [(b, c), (a, b)]
    tidy_moves.go(ordered, 0, 2, lambda move, done: None)
    assert (b.read_text(), c.read_text()) == ("1", "2")
    tidy_moves.go(ordered, 2, 0, lambda move, done: None)
    assert (a.read_text(), b.read_text()) == ("1", "2")
    assert tidy_moves.in_order([(b, c), (c, b)]) is None


@pytest.fixture
def in_use(monkeypatch):
    """Files with one of these names cannot be moved."""
    names: set[str] = set()
    real = Path.rename

    def rename(self, new):
        if self.name in names:
            raise PermissionError(13, "in use")
        return real(self, new)

    monkeypatch.setattr(Path, "rename", rename)
    return names


VIDEO, WORDS = "Dune.2021.1080p-GRP.mkv", "Dune.2021.1080p-GRP.en.srt"


@pytest.mark.parametrize("action", ["resume", "undo"])
async def test_a_title_stuck_halfway_can_go_on_or_back(media, service, in_use, action):
    before = _library(media)
    # Neither the video can move nor the subtitle move back.
    in_use |= {VIDEO, f"{DUNE} - 1080p.en.srt"}
    await _all(service)
    run = service.last_run()
    assert run.titles[0].state is TidyState.MOVING and "Dune" in run.stopped
    in_use.clear()
    await getattr(service, action)()
    await service._task
    assert not service.last_run().stopped
    if action == "undo":
        assert _files(media) == before
    else:
        assert _states(service) == [TidyState.DONE] * 2


async def test_after_a_crash_a_file_in_use_puts_back_what_moved_before_it(
    media, store, torrent_client, jellyfin, service, monkeypatch, in_use
):
    before = _library(media)

    class Crash(BaseException):
        pass

    real = tidy_moves._move

    def move(old, new):
        if old.name == VIDEO:
            raise Crash
        real(old, new)

    monkeypatch.setattr(tidy_moves, "_move", move)
    with pytest.raises(Crash):
        await _all(service)
    monkeypatch.setattr(tidy_moves, "_move", real)
    in_use.add(VIDEO)
    again = _service(store, torrent_client, jellyfin)
    await again.resume()
    await again._task
    assert _states(again) == [TidyState.SKIPPED, TidyState.DONE]
    assert {n: t for n, t in _files(media).items() if "Dune" in n} == {
        n: t for n, t in before.items() if "Dune" in n
    }


async def test_continuing_does_not_move_or_book_twice(media, service, jellyfin, store):
    folder = media / "Movies" / "Dune"
    jobs = {}
    # The names move up by one, so doing it twice would mix them up.
    names = {"a": "Dune.2021.1080p.A.mkv", "b": "Dune.2021.1080p.B.mkv"}
    for name, file in names.items():
        _write(folder / file, name)
        job = store.create_job(
            torrent_hash=name * 40, release_name=name, media_type=MediaType.MOVIE, tmdb_id=1
        )
        store.update_job(
            job.id,
            status=JobStatus.DONE,
            dest_path=str(folder),
            placed_paths=[str(folder / file)],
        )
        jobs[name] = job.id
    jellyfin.blind = True
    await _all(service)
    jellyfin.blind = False
    await service.resume()
    await service._task
    assert _states(service) == [TidyState.DONE]
    for name, job_id in jobs.items():
        [path] = store.get_job_by_id(job_id).placed_paths
        assert Path(path).read_text() == name
    assert (await service.preview()).titles == []


@pytest.mark.parametrize("then", ["resume", "undo"])
@pytest.mark.parametrize("undoing", [False, True])
@pytest.mark.parametrize("at", range(1, 4))
async def test_a_crash_before_a_move_was_counted(
    media, store, torrent_client, jellyfin, service, monkeypatch, at, undoing, then
):
    before = _library(media)
    if undoing:
        await _all(service)

    class Crash(BaseException):
        pass

    calls, real = [], TidyStore.set_done

    def set_done(self, row_id, done):
        calls.append(done)
        if len(calls) == at:
            raise Crash
        real(self, row_id, done)

    monkeypatch.setattr(TidyStore, "set_done", set_done)
    with pytest.raises(Crash):
        if undoing:
            await service.undo()
            await service._task
        else:
            await _all(service)
    monkeypatch.setattr(TidyStore, "set_done", real)
    again = _service(store, torrent_client, jellyfin)
    await getattr(again, then)()
    await again._task
    assert not again.last_run().stopped
    if undoing or then == "undo":
        assert _files(media) == before
    else:
        assert all("tmdbid" in name for name in _files(media))


@pytest.mark.parametrize("empty", [True, False])
async def test_undo_without_the_drive_changes_nothing(media, service, empty):
    before = _library(media)
    await _all(service)
    away = (media / "Movies").rename(media / "away")
    if empty:
        (media / "Movies").mkdir()
    await service.undo()
    await service._task
    assert TidyState.UNDONE not in _states(service) and service.last_run().stopped
    if empty:
        (media / "Movies").rmdir()
    away.rename(media / "Movies")
    await service.resume()
    await service._task
    assert _states(service) == [TidyState.UNDONE] * 2
    assert _files(media) == before


async def test_play_states_that_do_not_stick_are_reported(media, service, jellyfin):
    _library(media)
    jellyfin.states[jellyfin.item_id(media / "Movies/Dune.2021.1080p-GRP")] = [HALFWAY]

    async def forget(item_id, states):
        return PlayStatesRestoreResult(restored=len(states))

    jellyfin.restore_play_states = forget
    await _all(service)
    run = service.last_run()
    assert run.stopped == tidy_module.SOME_NOT_RESTORED and run.titles[0].detail


@pytest.mark.parametrize("deleted", ["all", "one"])
async def test_undo_after_something_was_deleted(media, service, deleted):
    movies = media / "Movies"
    _write(movies / "Dune.2021.2160p/Dune.2021.2160p.mkv", "big")
    _write(movies / "Dune.2021.720p/Dune.2021.720p.mkv", "small")
    _write(movies / "Heat (1995)/Heat (1995).mkv", "heat")
    await _all(service)
    (movies / DUNE / f"{DUNE} - 720p.mkv").unlink()
    if deleted == "all":
        (movies / DUNE / f"{DUNE} - 2160p.mkv").unlink()
    await service.undo()
    await service._task
    assert _states(service) == [TidyState.UNDONE] * 2 and not service.last_run().stopped
    expected = {"Heat (1995)/Heat (1995).mkv": "heat"}
    if deleted == "one":
        expected["Dune.2021.2160p/Dune.2021.2160p.mkv"] = "big"
    assert _files(media) == expected
    assert "720p" in service.last_run().titles[0].detail


async def test_a_file_that_came_after_the_preview_is_not_left_behind(media, service):
    before = _library(media)
    prints = [t.fingerprint for t in (await service.preview()).titles]
    await service.start(TidyRunRequest(fingerprints=prints))
    new = _write(media / "Movies/Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.fr.srt", "new")
    await service._task
    assert _states(service) == [TidyState.SKIPPED, TidyState.DONE]
    assert service.last_run().titles[0].detail == tidy_module.CHANGED_SINCE
    assert new.exists() and before.keys() - _files(media).keys() == {"Heat (1995)/Heat (1995).mkv"}


async def test_what_came_after_the_rename_goes_back_too(media, service):
    before = _library(media)
    await _all(service)
    folder = media / "Movies" / DUNE
    _write(folder / f"{DUNE} - 1080p.fr.srt", "french")
    _write(folder / "extras/a.txt", "extra")
    await service.undo()
    await service._task
    assert _files(media) == before | {
        "Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.fr.srt": "french",
        "Dune.2021.1080p-GRP/extras/a.txt": "extra",
    }


async def _later(jellyfin, media):
    new = jellyfin.item_id(media / "Movies" / DUNE)
    later = HALFWAY.model_copy(
        update={"position_ticks": 99, "last_played_at": datetime(2026, 12, 21, tzinfo=UTC)}
    )
    jellyfin.states[new] = [later]
    return later


@pytest.mark.parametrize("empty_answers", [1, 99])
async def test_undo_waits_for_jellyfin_to_list_what_was_watched(
    media, service, jellyfin, empty_answers
):
    _library(media)
    old = jellyfin.item_id(media / "Movies/Dune.2021.1080p-GRP")
    jellyfin.states[old] = [HALFWAY]
    await _all(service)
    later = await _later(jellyfin, media)
    real, calls = jellyfin.library_files_of_all, []

    async def listing():
        calls.append(1)
        if len(calls) <= empty_answers:
            return LibraryListingResponse(titles=[])
        return await real()

    jellyfin.library_files_of_all = listing
    await service.undo()
    await service._task
    if empty_answers == 1:
        assert jellyfin.states[old] == [later]
        return
    assert _states(service) == [TidyState.DONE] * 2
    assert service.last_run().stopped == tidy_module.SOME_NOT_UNDONE
    jellyfin.library_files_of_all = real
    await service.resume()
    await service._task
    assert _states(service) == [TidyState.UNDONE] * 2 and jellyfin.states[old] == [later]


async def test_undo_goes_on_past_a_title_that_cannot(media, service):
    _library(media)
    await _all(service)
    theirs = _write(media / "Movies/Dune.2021.1080p-GRP/Dune.2021.1080p-GRP.mkv", "theirs")
    await service.undo()
    await service._task
    run = service.last_run()
    assert _states(service) == [TidyState.DONE, TidyState.UNDONE]
    assert "already there" in run.titles[0].detail and run.stopped
    assert theirs.read_text() == "theirs"
    assert (media / "Movies" / DUNE / f"{DUNE} - 1080p.mkv").read_text() == "dune"


async def test_a_torrent_added_later_is_seen_before_moving(media, service, torrent_client):
    _library(media)
    await _all(service)
    path = str(media / "Movies" / DUNE).upper()
    torrent_client.transfers.return_value = {"data": [{"content_path": path}]}
    await service.undo()
    await service._task
    assert _states(service) == [TidyState.DONE, TidyState.UNDONE]
    assert service.last_run().titles[0].detail == tidy_module.IN_TORRENT


async def test_a_busy_jellyfin_is_asked_again(media, service, jellyfin):
    _library(media)
    real, calls = jellyfin.library_files_of_all, []

    async def listing():
        calls.append(1)
        if len(calls) % 2 == 0:
            raise AppException(502, ErrorCode.DOWNSTREAM_UNAVAILABLE, "busy")
        return await real()

    jellyfin.library_files_of_all = listing
    prints = [t.fingerprint for t in (await service.preview()).titles]
    calls.append(1)
    await service.start(TidyRunRequest(fingerprints=prints))
    await service._task
    assert _states(service) == [TidyState.DONE] * 2


@pytest.mark.parametrize("missing_answers", [1, 99])
async def test_play_states_are_tried_again_and_then_reported(
    media, service, jellyfin, missing_answers
):
    _library(media)
    old = jellyfin.item_id(media / "Movies/Dune.2021.1080p-GRP")
    jellyfin.states[old] = [HALFWAY]
    real, calls = jellyfin.restore_play_states, []

    async def restore(item_id, states):
        calls.append(1)
        if len(calls) <= missing_answers:
            return PlayStatesRestoreResult(missing=states)
        return await real(item_id, states)

    jellyfin.restore_play_states = restore
    await _all(service)
    run = service.last_run()
    if missing_answers == 1:
        assert jellyfin.states[jellyfin.item_id(media / "Movies" / DUNE)] == [HALFWAY]
        assert not run.stopped
        return
    assert run.stopped == tidy_module.SOME_NOT_RESTORED
    assert run.titles[0].detail and _states(service) == [TidyState.DONE, TidyState.WAITING]


def test_routes_and_their_answers(app_client, context, jellyfin_client, torrent_client, media):
    torrent_client.transfers.return_value = {"data": []}
    jellyfin_client.library_files_of_all.return_value = LibraryListingResponse(titles=[])
    base = "/api/v1/library/tidy"
    assert app_client.get(base).json() == {"titles": [], "tidy_count": 0}
    assert app_client.get(f"{base}/run").json() == {"run": None}
    assert app_client.post(base, json={"fingerprints": []}).status_code == 422
    assert app_client.post(base, json={"fingerprints": ["x"]}).status_code == 409
    assert app_client.post(f"{base}/run/undo").status_code == 409
    assert app_client.post(f"{base}/run/continue").status_code == 409

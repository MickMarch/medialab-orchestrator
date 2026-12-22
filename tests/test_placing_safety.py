"""No download may replace, remove or claim a file that is not its own, whatever
fails or restarts along the way."""

import asyncio
import contextlib
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from medialab_contracts import (
    LibraryDeletionPlan,
    LibraryTitle,
    LibraryTitlesResponse,
    MediaType,
    ShowNumbering,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services import library as library_module
from medialab_orchestrator.services import rename as rename_module
from medialab_orchestrator.services.deletion import DeletionService, plan_deletion
from medialab_orchestrator.services.library import removal_targets
from medialab_orchestrator.services.worker import PipelineWorker
from medialab_orchestrator.store import JobStatus

ID = 438631
NAME = f"Dune (2021) [tmdbid-{ID}]"
A, B = "a" * 40, "b" * 40


@pytest.fixture
def media(tmp_path, mocker):
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    mocker.patch.object(config, "media_host_dir", "F:/Media")
    (tmp_path / "Movies").mkdir(parents=True)
    (tmp_path / "Shows").mkdir(parents=True)
    return tmp_path


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def env(store, watchlist, notices):
    torrent, jellyfin = AsyncMock(), AsyncMock()
    torrent.transfers.return_value = {"data": []}
    torrent.tmdb_detail.return_value = {
        "data": {
            "title": "Dune",
            "name": "Dune",
            "release_date": "2021-10-01",
            "first_air_date": "2021-01-01",
        }
    }
    torrent.show_numbering.side_effect = lambda tmdb_id, group: ShowNumbering(
        tmdb_id=tmdb_id, episodes=[]
    )
    jellyfin.library_titles.return_value = LibraryTitlesResponse(titles=[])
    return (
        PipelineWorker(
            store=store,
            torrent_client=torrent,
            jellyfin_client=jellyfin,
            watchlist=watchlist,
            notices=notices,
        ),
        torrent,
        jellyfin,
    )


def job(store, rel, h, mt=MediaType.MOVIE):
    return store.create_job(torrent_hash=h, release_name=rel, media_type=mt, tmdb_id=ID)


def texts(root):
    return {
        p.relative_to(root.parent).as_posix(): p.read_text()
        for p in root.parent.rglob("*")
        if p.is_file()
    }


def lock(monkeypatch, *names):
    real = rename_module.shutil.move

    def mv(s, d):
        if Path(s).name in names:
            raise PermissionError
        return real(s, d)

    monkeypatch.setattr(rename_module.shutil, "move", mv)
    return lambda: monkeypatch.setattr(rename_module.shutil, "move", real)


async def test_reserved_name_taken_by_other_job(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p.A/a.mkv", "AAAA")
    job(store, "Dune.2021.1080p.A", A)
    unlock = lock(monkeypatch, "a.mkv")
    await worker.process(A)
    write(rename_module.staging_root(root) / "Dune.2021.1080p.B/b.mkv", "BBBBBBBB")
    job(store, "Dune.2021.1080p.B", B)
    assert (await worker.process(B)).status is JobStatus.DONE
    unlock()
    await worker.process(A)
    assert "BBBBBBBB" in texts(root).values(), texts(root)


async def test_delete_failed_job_takes_other_copy(media, store, env, monkeypatch):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p.A/a.mkv", "AAAA")
    ja = job(store, "Dune.2021.1080p.A", A)
    lock(monkeypatch, "a.mkv")
    await worker.process(A)
    write(rename_module.staging_root(root) / "Dune.2021.1080p.B/b.mkv", "BBBBBBBB")
    job(store, "Dune.2021.1080p.B", B)
    await worker.process(B)
    await DeletionService(store=store, torrent_client=torrent, jellyfin_client=jellyfin).execute(
        store.get_job_by_id(ja.id)
    )
    assert "BBBBBBBB" in texts(root).values(), texts(root)


async def test_locked_extra_then_retry(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p/dune.mkv", "THE WHOLE MOVIE")
    write(rename_module.staging_root(root) / "Dune.2021.1080p/sample.mkv", "smp")
    job(store, "Dune.2021.1080p", A)
    unlock = lock(monkeypatch, "sample.mkv")
    await worker.process(A)
    unlock()
    await worker.process(A)
    assert "THE WHOLE MOVIE" in texts(root).values(), texts(root)


async def test_pack_same_quality_retry(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Shows"
    s = rename_module.staging_root(root) / "Dune.S01"
    write(s / "Dune.S01E01.1080p.mkv", "FIRST")
    write(s / "Dune.S01E01.1080p.x265.mkv", "SECOND!")
    job(store, "Dune.S01", A, MediaType.SHOW)
    unlock = lock(monkeypatch, "Dune.S01E01.1080p.x265.mkv")
    await worker.process(A)
    unlock()
    await worker.process(A)
    assert "FIRST" in texts(root).values(), texts(root)


async def test_second_two_disc_copy(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    for rel, h, c in (("Dune.2021.1080p.A", A, "A"), ("Dune.2021.1080p.B", B, "BB")):
        for n in "12":
            write(rename_module.staging_root(root) / f"{rel}/dune.cd{n}.avi", c * 5 + n)
        job(store, rel, h)
        await worker.process(h)
    v = texts(root).values()
    assert {"AAAAA1", "AAAAA2"} <= set(v), texts(root)


async def test_disc_retry_keeps_suffix(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    for n in "12":
        write(rename_module.staging_root(root) / f"Dune.2021.1080p/dune.cd{n}.avi", "A" * 5 + n)
    job(store, "Dune.2021.1080p", A)
    unlock = lock(monkeypatch, "dune.cd2.avi")
    await worker.process(A)
    unlock()
    await worker.process(A)
    assert any(k.endswith("-cd2.avi") for k in texts(root)), texts(root)


async def test_disc_sample_same_stem(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "dune.cd1.avi", "MOVIE PART ONE")
    write(s / "dune.cd2.avi", "MOVIE PART 2")
    write(s / "Sample/dune.cd1.avi", "s")
    job(store, "Dune.2021.1080p", A)
    await worker.process(A)
    t = texts(root)
    assert t[f"Movies/{NAME}/{NAME} - 1080p-cd1.avi"] == "MOVIE PART ONE", t


async def test_scan_failure_retry_root_equals_library_folder_show(media, store, env):
    worker, _, jellyfin = env
    root = media / "Shows"
    rel = "Dune S01-S02 (1080p)"
    write(root / rel / "Season 1/Dune S01E01.mkv", "OLD EPISODE")
    jellyfin.library_titles.return_value = LibraryTitlesResponse(
        titles=[
            LibraryTitle(
                item_id="1" * 32,
                media_type=MediaType.SHOW,
                title="Dune",
                tmdb_id=ID,
                path=f"F:\\Media\\Shows\\{rel}",
            )
        ]
    )
    write(rename_module.staging_root(root) / f"{rel}/Dune S02E01.mkv", "NEW EPISODE!")
    job(store, rel, A, MediaType.SHOW)
    jellyfin.scan.side_effect = RuntimeError("jellyfin down")
    await worker.process(A)
    before = texts(root)
    assert len(before) == 2, before
    jellyfin.scan.side_effect = None
    await worker.process(A)
    await worker.process(A)
    assert sorted(before.values()) == sorted(texts(root).values()), (before, texts(root))


async def test_scan_failure_retry_root_equals_library_folder_movie(media, store, env):
    worker, _, jellyfin = env
    root = media / "Movies"
    rel = "Dune (2021)"
    write(root / rel / "Dune (2021).mkv", "OLD COPY")
    write(rename_module.staging_root(root) / f"{rel}/Dune.1080p.mkv", "NEW COPY 1080")
    job(store, rel, A)
    jellyfin.scan.side_effect = RuntimeError("jellyfin down")
    await worker.process(A)
    before = texts(root)
    assert len(before) == 2, before
    jellyfin.scan.side_effect = None
    await worker.process(A)
    assert sorted(before.values()) == sorted(texts(root).values()), (before, texts(root))


async def test_delete_job_root_equals_library_folder(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    rel = "Dune (2021)"
    write(root / rel / "Dune (2021).mkv", "OLD COPY")
    write(rename_module.staging_root(root) / f"{rel}/Dune.1080p.mkv", "NEW COPY 1080")
    job(store, rel, A)
    done = await worker.process(A)
    assert done.status is JobStatus.DONE
    await DeletionService(store=store, torrent_client=torrent, jellyfin_client=jellyfin).execute(
        done
    )
    assert "OLD COPY" in texts(root).values(), texts(root)


async def test_two_jobs_finish_together(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    for rel, h, c in (("Dune.2021.1080p.A", A, "AAAA"), ("Dune.2021.1080p.B", B, "BBBBBBB")):
        write(rename_module.staging_root(root) / f"{rel}/m.mkv", c)
        job(store, rel, h)
    await asyncio.gather(worker.process(A), worker.process(B))
    assert {"AAAA", "BBBBBBB"} <= set(texts(root).values()), texts(root)


async def test_subtitle_of_wmv_survives(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    write(root / NAME / f"{NAME} - 1080p.wmv", "old")
    write(root / NAME / f"{NAME} - 1080p.en.srt", "OLD SUBS")
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "new!!")
    write(s / "m.en.srt", "new")
    job(store, "Dune.2021.1080p", A)
    await worker.process(A)
    assert "OLD SUBS" in texts(root).values(), texts(root)


async def test_orphan_subtitle_survives(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    write(root / NAME / f"{NAME} - 720p.mkv", "o")
    write(root / NAME / f"{NAME} - 1080p.en.srt", "OLD SUBS")
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "new!!")
    write(s / "m.en.srt", "new")
    job(store, "Dune.2021.1080p", A)
    await worker.process(A)
    assert "OLD SUBS" in texts(root).values(), texts(root)


async def test_extras_differing_in_case(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "MOVIEMOVIE")
    write(s / "A/Bonus.mkv", "one")
    write(s / "B/bonus.mkv", "three")
    job(store, "Dune.2021.1080p", A)
    await worker.process(A)
    assert {"one", "three"} <= set(texts(root).values()), texts(root)


async def test_same_size_copy_then_delete(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    write(root / NAME / f"{NAME} - 1080p.mkv", "USERS")
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "OTHER")
    job(store, "Dune.2021.1080p", A)
    done = await worker.process(A)
    await DeletionService(store=store, torrent_client=torrent, jellyfin_client=jellyfin).execute(
        done
    )
    assert "USERS" in texts(root).values(), texts(root)


async def test_prefix_only_folder(media, store, env):
    worker, _, jellyfin = env
    root = media / "Movies"
    write(root / "Dune/Dune Extended Edition.mkv", "o")
    jellyfin.library_titles.return_value = LibraryTitlesResponse(
        titles=[
            LibraryTitle(
                item_id="1" * 32,
                media_type=MediaType.MOVIE,
                title="Dune",
                tmdb_id=ID,
                path="F:\\Media\\Movies\\Dune\\Dune Extended Edition.mkv",
            )
        ]
    )
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "new")
    job(store, "Dune.2021.1080p", A)
    assert Path((await worker.process(A)).dest_path).name == NAME


async def test_partial_pack_jellyfin_back_on_retry(media, store, env, monkeypatch):
    """Control: files of the first try stay owned when the folder changes."""
    worker, _, jellyfin = env
    root = media / "Shows"
    s = rename_module.staging_root(root) / "Dune.S01"
    write(root / "Dune (2021)/Season 01/Dune S01E09.mkv", "old")
    write(s / "Dune.S01E01.1080p.mkv", "e1")
    write(s / "Dune.S01E02.1080p.mkv", "e2")
    job(store, "Dune.S01", A, MediaType.SHOW)
    unlock = lock(monkeypatch, "Dune.S01E02.1080p.mkv")
    await worker.process(A)
    unlock()
    d = await worker.process(A)
    assert len(d.placed_paths) == 2 and set(texts(root).values()) == {"old", "e1", "e2"}


async def test_new_copy_put_in_disc_rip_folder(media, store, env):
    worker, _, jellyfin = env
    root = media / "Movies"
    write(root / "Dune (2021)/VIDEO_TS/VTS_01_1.VOB", "dvd")
    jellyfin.library_titles.return_value = LibraryTitlesResponse(
        titles=[
            LibraryTitle(
                item_id="1" * 32,
                media_type=MediaType.MOVIE,
                title="Dune",
                tmdb_id=ID,
                path="F:\\Media\\Movies\\Dune (2021)",
            )
        ]
    )
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "new")
    job(store, "Dune.2021.1080p", A)
    assert Path((await worker.process(A)).dest_path).name == NAME


class Crash(BaseException):
    pass


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("k", range(14))
async def test_crash_everywhere(media, store, env, monkeypatch, k, after):
    worker, *_ = env
    root = media / "Movies"
    write(root / NAME / f"{NAME} - 1080p.mkv", "OLD COPY")
    write(root / NAME / f"{NAME} - 1080p.en.srt", "OLD SUB")
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    want = {"NEW MOVIE LONG", "new sub", "smp", "OLD COPY", "OLD SUB"}
    write(s / "d.mkv", "NEW MOVIE LONG")
    write(s / "d.en.srt", "new sub")
    write(s / "sample.mkv", "smp")
    job(store, "Dune.2021.1080p", A)
    n = {"i": 0, "on": True}

    def wrap(f):
        def g(*a, **kw):
            hit = n["on"] and n["i"] == k
            n["i"] += 1
            if hit and not after:
                raise Crash
            out = f(*a, **kw)
            if hit:
                raise Crash
            return out

        return g

    monkeypatch.setattr(rename_module.shutil, "move", wrap(rename_module.shutil.move))
    monkeypatch.setattr(rename_module.shutil, "rmtree", wrap(rename_module.shutil.rmtree))
    monkeypatch.setattr(Path, "rename", wrap(Path.rename))
    real = store.update_job
    monkeypatch.setattr(store, "update_job", wrap(real))
    with contextlib.suppress(Crash):
        await worker.process(A)
    n["on"] = False
    assert want <= set(texts(root).values()), texts(root)
    d = await worker.process(A)
    assert d.status is JobStatus.DONE and len(d.placed_paths) == 3, d
    assert sorted(texts(root).values()) == sorted(want)
    assert not any("OLD" in Path(p).read_text() for p in d.placed_paths)


async def test_same_job_processed_twice(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "new")
    j = job(store, "Dune.2021.1080p", A)
    await asyncio.gather(worker.process(A), worker.process(A))
    assert store.get_job_by_id(j.id).status is JobStatus.DONE, store.get_job_by_id(j.id).last_error


async def test_same_job_twice_first_locked(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "THE MOVIE")
    write(s / "sample.mkv", "smp")
    j = job(store, "Dune.2021.1080p", A)
    real = rename_module.shutil.move
    seen = []

    def mv(a, b):
        if Path(a).name == "sample.mkv" and not seen:
            seen.append(1)
            raise PermissionError
        return real(a, b)

    monkeypatch.setattr(rename_module.shutil, "move", mv)
    await asyncio.gather(worker.process(A), worker.process(A))
    await worker.process(A)
    p = store.get_job_by_id(j.id)
    assert "THE MOVIE" in [Path(x).read_text() for x in p.placed_paths], (
        p.placed_paths,
        texts(root),
    )


async def test_scan_failed_job_steals_redownload(media, store, env):
    worker, _, jellyfin = env
    root = media / "Movies"
    f = rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv"
    write(f, "first")
    job(store, "Dune.2021.1080p", A)
    jellyfin.scan.side_effect = RuntimeError("down")
    await worker.process(A)
    jellyfin.scan.side_effect = None
    write(f, "SECOND")
    job(store, "Dune.2021.1080p", B)  # still downloading
    ra = await worker.process(A)
    assert f.exists() and ra.status is JobStatus.DONE, (ra.status, ra.last_error, texts(root))


async def test_steal_then_delete(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    f = rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv"
    write(f, "first")
    job(store, "Dune.2021.1080p", A)
    jellyfin.scan.side_effect = RuntimeError("down")
    await worker.process(A)
    jellyfin.scan.side_effect = None
    write(f, "SECOND")
    b = job(store, "Dune.2021.1080p", B)
    await worker.process(A)
    assert (await worker.process(B)).status is JobStatus.DONE, store.get_job_by_id(b.id).last_error


async def test_job_from_before_upgrade_failed_at_scan(media, store, env):
    worker, *_ = env
    root = media / "Movies"
    p = write(root / "Dune (2021)/Dune (2021).mkv", "x")
    a = job(store, "Dune.2021.1080p", A)
    store.update_job(
        a.id,
        status=JobStatus.FAILED,
        dest_path=str(p.parent),
        placed_paths=[str(p)],
        last_error="SCAN: down",
    )
    d = await worker.process(A)
    assert d.status is JobStatus.DONE, d.last_error


async def test_staging_replaced_after_plan(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    f = write(s / "m.mkv", "new")
    job(store, "Dune.2021.1080p", A)
    u = lock(monkeypatch, "m.mkv")
    await worker.process(A)
    u()
    f.rename(s / "renamed.mkv")
    d = await worker.process(A)
    assert d.status is JobStatus.DONE, (d.last_error, texts(root))


async def test_main_removed_from_staging(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    f = write(s / "m.mkv", "the movie")
    write(s / "sample.mkv", "smp")
    job(store, "Dune.2021.1080p", A)
    u = lock(monkeypatch, "m.mkv", "sample.mkv")
    await worker.process(A)
    u()
    f.unlink()
    d = await worker.process(A)
    assert d.status is not JobStatus.DONE, d.placed_paths


async def test_foreign_file_claimed(media, store, env, monkeypatch):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    f = write(s / "m.mkv", "new")
    job(store, "Dune.2021.1080p", A)
    u = lock(monkeypatch, "m.mkv")
    await worker.process(A)
    u()
    f.unlink()
    write(root / NAME / f"{NAME} - 1080p.mkv", "USERS OWN")
    d = await worker.process(A)
    assert d.placed_paths == [], d.placed_paths


async def test_unfinished_copy_survives_removing_what_blocks_it(media, store, env, monkeypatch):
    worker, *_ = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "ONLY COPY")
    job(store, "Dune.2021.1080p", A)
    target = root / NAME / f"{NAME} - 1080p.mkv"
    real = rename_module.shutil.move

    def mv(a, b):
        out = real(a, b)
        write(target, "blocker")
        return out

    monkeypatch.setattr(rename_module.shutil, "move", mv)
    monkeypatch.setattr(Path, "rename", lambda self, d: (_ for _ in ()).throw(PermissionError()))
    await worker.process(A)
    monkeypatch.undo()
    assert "ONLY COPY" in texts(root).values()
    assert removal_targets([target], root=root, kept=set(), only_known_videos=True) == [target]


async def test_delete_while_placing(media, store, env, monkeypatch):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "new")
    write(s / "sample.mkv", "smp")
    a = job(store, "Dune.2021.1080p", A)
    go, hold = threading.Event(), threading.Event()
    real = Path.rename

    def rn(self, d):
        out = real(self, d)
        go.set()
        hold.wait(5)
        return out

    monkeypatch.setattr(Path, "rename", rn)
    task = asyncio.create_task(worker.process(A))
    await asyncio.to_thread(go.wait, 5)
    dl = asyncio.create_task(
        DeletionService(store=store, torrent_client=torrent, jellyfin_client=jellyfin).execute(
            store.get_job_by_id(a.id)
        )
    )
    await asyncio.sleep(0.3)
    hold.set()
    await asyncio.gather(dl, task, return_exceptions=True)
    j = store.get_job_by_id(a.id)
    assert j.status is JobStatus.DELETED and not texts(root), (j.status, j.last_error, texts(root))


async def test_crash_unrecorded_then_deleted(media, store, env, monkeypatch):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "new")
    a = job(store, "Dune.2021.1080p", A)
    real = Path.rename

    def rn(self, d):
        real(self, d)
        raise Crash

    monkeypatch.setattr(Path, "rename", rn)
    with pytest.raises(Crash):
        await worker.process(A)
    await DeletionService(store=store, torrent_client=torrent, jellyfin_client=jellyfin).execute(
        store.get_job_by_id(a.id)
    )
    assert not texts(root), texts(root)


async def test_redo_name_after_nfo(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p.A/m.mkv", "a")
    job(store, "Dune.2021.1080p.A", A)
    d = await worker.process(A)
    write(root / NAME / f"{NAME} - 1080p.nfo", "meta")
    await DeletionService(store=store, torrent_client=torrent, jellyfin_client=jellyfin).execute(d)
    write(rename_module.staging_root(root) / "Dune.2021.1080p.B/m.mkv", "b")
    job(store, "Dune.2021.1080p.B", B)
    assert (await worker.process(B)).placed_paths[0].endswith("- 1080p.mkv")


def deletion(store, env):
    return DeletionService(store=store, torrent_client=env[1], jellyfin_client=env[2])


X = f"{NAME} - 1080p.mkv"


async def crash_before_rename(worker, monkeypatch):
    real = Path.rename

    def rn(self, d):
        raise Crash

    monkeypatch.setattr(Path, "rename", rn)
    with pytest.raises(Crash):
        await worker.process(A)
    monkeypatch.setattr(Path, "rename", real)


@pytest.mark.parametrize("then", ["retry", "delete"])
async def test_recorded_then_foreign(media, store, env, monkeypatch, then):
    worker = env[0]
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "ours")
    a = job(store, "Dune.2021.1080p", A)
    await crash_before_rename(worker, monkeypatch)
    write(root / NAME / X, "FOREIGN")
    if then == "retry":
        d = await worker.process(A)
        assert d.status is JobStatus.FAILED and "ours" in texts(root).values()
        await deletion(store, env).execute(d)
    else:
        await deletion(store, env).execute(a)
    assert list(texts(root).values()) == ["FOREIGN"]
    assert not store.files_lock.locked()


async def test_lock_free_after_errors(media, store, env, monkeypatch):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    a = job(store, "nothing", A)
    await worker.process(A)
    assert not store.files_lock.locked() and not worker._active
    write(rename_module.staging_root(root) / "nothing/m.mkv")
    monkeypatch.setattr(
        rename_module.shutil, "rmtree", lambda *_: (_ for _ in ()).throw(OSError("x"))
    )
    with pytest.raises(OSError):
        await deletion(store, env).execute(a)
    assert not store.files_lock.locked()


async def test_many_mixed_no_deadlock(media, store, env):
    worker = env[0]
    root = media / "Movies"
    hs = [c * 40 for c in "0123456789"]
    js = []
    for i, h in enumerate(hs):
        write(rename_module.staging_root(root) / f"Dune.2021.1080p.{i}/m.mkv", h[:3] + "z" * i)
        js.append(job(store, f"Dune.2021.1080p.{i}", h))
    await asyncio.wait_for(
        asyncio.gather(
            *[worker.process(h) for h in hs for _ in "ab"],
            *[deletion(store, env).execute(j) for j in js[:4]],
            return_exceptions=True,
        ),
        20,
    )
    keep = {h[:3] + "z" * i for i, h in enumerate(hs) if i >= 4}
    assert keep <= set(texts(root).values()), texts(root)
    assert all(store.get_job_by_id(j.id).status is JobStatus.DELETED for j in js[:4]), [
        (store.get_job_by_id(j.id).status, store.get_job_by_id(j.id).last_error) for j in js[:4]
    ]


async def test_partly_placed_replan(media, store, env, monkeypatch):
    worker = env[0]
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "m.mkv", "THE MOVIE")
    write(s / "sample.mkv", "smp")
    job(store, "Dune.2021.1080p", A)
    u = lock(monkeypatch, "sample.mkv")
    await worker.process(A)
    u()
    (root / NAME / X).unlink()
    write(s / "extra.mkv", "e")  # same number of videos again
    d = await worker.process(A)
    assert d.status is not JobStatus.DONE, (d.placed_paths, texts(root))


async def test_unplaceable_video_reported_done(media, store, env):
    worker = env[0]
    root = media / "Movies"
    s = rename_module.staging_root(root) / "Dune.2021.1080p"
    write(s / "dune.wmv", "THE WHOLE MOVIE")
    write(s / "sample.mkv", "smp")
    job(store, "Dune.2021.1080p", A)
    assert (await worker.process(A)).status is JobStatus.FAILED
    d = await worker.process(A)
    assert d.status is not JobStatus.DONE, (d.placed_paths, texts(root))


async def test_old_job_owns_replacement(media, store, env):
    worker = env[0]
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p.A/m.mkv", "a")
    a = job(store, "Dune.2021.1080p.A", A)
    await worker.process(A)
    (root / NAME / X).unlink()  # removed in Jellyfin or Explorer
    write(rename_module.staging_root(root) / "Dune.2021.1080p.B/m.mkv", "BBB")
    job(store, "Dune.2021.1080p.B", B)
    await worker.process(B)
    await deletion(store, env).execute(a)
    assert "BBB" in texts(root).values(), texts(root)


async def test_delete_done_job_takes_other_staging(media, store, env):
    worker = env[0]
    root = media / "Movies"
    f = rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv"
    write(f, "a")
    a = job(store, "Dune.2021.1080p", A)
    await worker.process(A)
    write(f, "BBB")
    job(store, "Dune.2021.1080p", B)
    await deletion(store, env).execute(a)
    assert f.exists()


async def test_part_splits_folder(media, store, env, monkeypatch):
    worker = env[0]
    root = media / "Movies"
    write(root / "Dune (2021)/Dune (2021).mkv", "old")
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "ours")
    job(store, "Dune.2021.1080p", A)
    await crash_before_rename(worker, monkeypatch)
    write(rename_module.staging_root(root) / "Dune.2021.720p/m.mkv", "b")
    job(store, "Dune.2021.720p", B)
    assert Path((await worker.process(B)).dest_path).name == "Dune (2021)"


async def test_pack_stuck_after_library_delete(media, store, env, monkeypatch):
    worker = env[0]
    root = media / "Shows"
    s = rename_module.staging_root(root) / "Dune.S01"
    write(s / "Dune.S01E01.1080p.mkv", "e1")
    write(s / "Dune.S01E02.1080p.mkv", "e2")
    write(s / "Dune.S01E03.1080p.mkv", "e3")
    job(store, "Dune.S01", A, MediaType.SHOW)
    u = lock(monkeypatch, "Dune.S01E03.1080p.mkv")
    await worker.process(A)
    u()
    next(root.rglob("*E01*.mkv")).unlink()
    d = await worker.process(A)
    assert d.status is JobStatus.DONE, d.last_error


async def test_delete_during_meta(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv")
    a = job(store, "Dune.2021.1080p", A)
    go, hold = asyncio.Event(), asyncio.Event()
    val = torrent.tmdb_detail.return_value

    async def slow(*a, **k):
        go.set()
        await hold.wait()
        return val

    torrent.tmdb_detail.side_effect = slow
    p = asyncio.create_task(worker.process(A))
    await go.wait()
    await deletion(store, env).execute(a)
    hold.set()
    await p
    assert store.get_job_by_id(a.id).status is JobStatus.DELETED, store.get_job_by_id(
        a.id
    ).last_error


async def download(worker, store, root, rel, h, text, mt=MediaType.MOVIE, f="m.mkv"):
    write(rename_module.staging_root(root) / rel / f, text)
    j = job(store, rel, h, mt)
    await worker.process(h)
    return store.get_job_by_id(j.id)


async def released(worker, store, root):
    a = await download(worker, store, root, "Dune.2021.1080p.A", A, "a")
    (root / NAME / X).unlink()
    b = await download(worker, store, root, "Dune.2021.1080p.B", B, "BBB")
    a = store.get_job_by_id(a.id)
    assert a.placed_paths == [] and a.files_known and len(b.placed_paths) == 1
    return a, b


async def test_released_job_reclaims_folder_on_third_copy(media, store, env):
    worker = env[0]
    root = media / "Movies"
    a, b = await released(worker, store, root)
    await download(worker, store, root, "Dune.2021.720p.C", "c" * 40, "CCCC")
    await deletion(store, env).execute(a)
    assert {"BBB", "CCCC"} <= set(texts(root).values()), (
        store.get_job_by_id(a.id).placed_paths,
        texts(root),
    )


async def test_library_failed_delete_gives_folder_to_released_job(media, store, env):
    worker = env[0]
    root = media / "Movies"
    a, b = await released(worker, store, root)
    folder = root / NAME
    jobs = [
        j
        for j in store.list_jobs()
        if any(library_module._within_any(p, [folder]) for p in library_module._placed_paths(j))
    ]
    view = LibraryDeletionPlan(
        item_id="1" * 32, title="Dune", media_type=MediaType.MOVIE, tmdb_id=ID
    )
    t = LibraryTitle(
        item_id="1" * 32, media_type=MediaType.MOVIE, title="Dune", tmdb_id=ID, path="x"
    )
    svc = library_module.LibraryService(
        store=store, watchlist=None, torrent_client=None, jellyfin_client=None
    )
    svc._update_jobs(
        library_module._Plan(view=view, title=t, root=root, targets=[folder], jobs=jobs)
    )  # nothing could be deleted
    assert store.get_job_by_id(a.id).placed_paths == [], store.get_job_by_id(a.id).placed_paths


@pytest.mark.parametrize("mt", [MediaType.MOVIE, MediaType.SHOW])
async def test_old_empty_list_says_deleted_but_keeps_files(media, store, env, mt):
    root = media / ("Movies" if mt is MediaType.MOVIE else "Shows")
    p = write(root / "Dune (2021)/Dune (2021).mkv", "old")
    a = job(store, "Dune.2021", A, mt)
    store.update_job(a.id, status=JobStatus.DONE, dest_path=str(p.parent), placed_paths=[])
    pl = plan_deletion(store.get_job_by_id(a.id))
    assert pl.refused or pl.placed_paths, pl


async def test_null_movie_still_deletes(media, store, env):
    root = media / "Movies"
    p = write(root / "Dune (2021)/Dune (2021).mkv", "old")
    a = job(store, "Dune.2021", A)
    store.update_job(a.id, status=JobStatus.DONE, dest_path=str(p.parent))
    await deletion(store, env).execute(a)
    assert not texts(root)


async def test_retry_after_removal_takes_other_download(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    jellyfin.scan.side_effect = RuntimeError("down")
    a = await download(worker, store, root, "Dune.2021.1080p", A, "a")
    assert a.status is JobStatus.FAILED
    jellyfin.scan.side_effect = None
    (root / NAME / X).unlink()
    f = write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv", "BBB half")
    job(store, "Dune.2021.1080p", B)
    await worker.process(A)
    assert f.exists(), texts(root)


async def test_delete_during_stop_seeding(media, store, env):
    worker, torrent, jellyfin = env
    root = media / "Movies"
    write(rename_module.staging_root(root) / "Dune.2021.1080p/m.mkv")
    a = job(store, "Dune.2021.1080p", A)
    go, hold = asyncio.Event(), asyncio.Event()
    n = []

    async def slow(*a, **k):
        if not n:
            n.append(1)
            go.set()
            await hold.wait()

    torrent.remove_transfer.side_effect = slow
    p = asyncio.create_task(worker.process(A))
    await go.wait()
    await deletion(store, env).execute(a)
    hold.set()
    await p
    j = store.get_job_by_id(a.id)
    assert j.status is JobStatus.DELETED, j.last_error


async def test_show_release(media, store, env):
    worker = env[0]
    root = media / "Shows"
    a = await download(
        worker, store, root, "Dune.S01.1080p.A", A, "e1", MediaType.SHOW, "Dune.S01E01.mkv"
    )
    Path(a.placed_paths[0]).unlink()
    await download(
        worker, store, root, "Dune.S01.1080p.B", B, "BBB", MediaType.SHOW, "Dune.S01E01.mkv"
    )
    await download(
        worker, store, root, "Dune.S01.720p.C", "c" * 40, "CC", MediaType.SHOW, "Dune.S01E01.mkv"
    )
    await deletion(store, env).execute(a)
    assert set(texts(root).values()) == {"BBB", "CC"}

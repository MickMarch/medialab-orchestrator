"""No download may replace, remove or claim a file that is not its own, whatever
fails or restarts along the way."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from medialab_contracts import LibraryTitle, LibraryTitlesResponse, MediaType, ShowNumbering

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services import rename as rename_module
from medialab_orchestrator.services.deletion import DeletionService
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

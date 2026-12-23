"""Versions, existing folders, and that no copy ever takes another's place."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from medialab_contracts import LibraryTitle, LibraryTitlesResponse, MediaType

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import rename as rename_module
from medialab_orchestrator.services.library_folder import existing_folder
from medialab_orchestrator.services.rename import (
    MediaFile,
    free_beside,
    plan_rename,
    quality_label,
    staging_root,
    title_dir,
)
from medialab_orchestrator.services.worker import PipelineWorker
from medialab_orchestrator.store import JobStatus

DUNE = 438631
NAME = f"Dune (2021) [tmdbid-{DUNE}]"


@pytest.fixture
def root(tmp_path, mocker) -> Path:
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    mocker.patch.object(config, "media_host_dir", "F:/Media")
    (tmp_path / "Movies").mkdir()
    (tmp_path / "Shows").mkdir()
    return tmp_path / "Movies"


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _plan(root: Path, *names: str, folder=None, release="Dune.2021.1080p.WEB", **kwargs):
    source = root / release
    return plan_rename(
        media_type=MediaType.MOVIE,
        media_root=root,
        release_name=release,
        source=source,
        title="Dune",
        year=2021,
        tmdb_id=DUNE,
        folder=folder,
        files=[MediaFile(path=source / name, size=100 - i) for i, name in enumerate(names)],
        is_free=free_beside(()),
        **kwargs,
    )


def _placed(plan) -> list[str]:
    return [dest.relative_to(plan.scan_dir).as_posix() for _, dest in plan.moves]


@pytest.mark.parametrize(
    ("names", "label"),
    [
        (("Dune.2021.2160p.WEB",), "2160p"),
        (("Dune.2021.4K.UHD.BluRay",), "2160p"),
        (("dune", "Dune.2021.720p.WEB"), "720p"),
        (("Dune.2021.1080p.CAM.x264",), "CAM"),
        (("Dune.2021.1080p", "Dune.2021.1080p.HDTS.x264"), "CAM"),
        (("Dune.2021.1080p.HDCAM",), "CAM"),
        (("Dune.2021.4K",), "2160p"),
        (("Dune.2021.1080p.ts",), "1080p"),
        (("Cam.2018.2160p.BluRay",), "2160p"),
        (("Dune.2021.HQCAM.1080p",), "CAM"),
        (("Dune.2021.PreDVD.720p",), "CAM"),
        (("Dune.2021.1080p.TS.x264",), "CAM"),
        (("Dune.2021.TS",), "CAM"),
        (("Dune.2021.1080p.TS",), "1080p"),
        (("Dune.2021.Telecine.1080p",), "CAM"),
        (("The.Screener.1080p",), "1080p"),
        (("Dune.2021.1080p.MAX.TC.HDR.x265",), "1080p"),
        (("Dune.2021.1080p.HDRip.TS.x264",), "1080p"),
        (("Dune.2021.Theatrical.TC.1080p",), "1080p"),
        (("Dune.2021.1080p.HDTS.WEB",), "CAM"),
        (("Cam", "Cam (2018) [1080p] [WEBRip]"), "1080p"),
        (("Cam", "Cam (2018) [1080p]"), "1080p"),
        (("ts-dune.1080p", "Dune.2021.1080p.BluRay.x264-TS"), "1080p"),
        (("Dune.2021.1080p.AMZN.DDP5.1-TS",), "1080p"),
        (("Dune.2021.1080p.BDRemux-TS",), "1080p"),
        (("Dune.2021.1080p.HDRip.x264-SCR",), "1080p"),
        (("TC.2160p.UHD",), "2160p"),
        (("Cam.Girl.1080p",), "1080p"),
        (("Cam 1080p", "Cam 1080p"), "1080p"),
        (("Dune.2021.HDTSRip",), "CAM"),
        (("Dune.HDCAM.1080p",), "CAM"),
        (("Dune (2021) 1080p CAM V2",), "CAM"),
        (("Blade.Runner.2049.2017.CAM.1080p",), "CAM"),
        (("Dune",), ""),
    ],
)
def test_the_label_of_a_movie(names, label):
    assert quality_label(MediaType.MOVIE, *names) == label


def test_an_episode_is_never_a_cam():
    assert quality_label(MediaType.SHOW, "Show.S01E01.1080p.TS.x264") == "1080p"


def test_the_id_is_left_out_when_there_is_none():
    assert title_dir("Dune", 2021, DUNE) == NAME
    assert title_dir("Dune", 2021) == "Dune (2021)"


def test_a_movie_carries_its_id_and_quality(root):
    plan = _plan(root, "dune.mkv", "dune.en.srt", "dune.commentary.mka", "sample.mkv")
    assert plan.scan_dir == root / NAME
    assert _placed(plan) == [
        f"{NAME} - 1080p.mkv",
        f"{NAME} - 1080p.en.srt",
        f"{NAME} - 1080p.commentary.mka",
        "extras/sample.mkv",
    ]


def test_a_copy_of_the_same_quality_is_numbered(root):
    _write(root / NAME / f"{NAME} - 1080p.mp4")
    _write(root / NAME / "extras" / "sample.mkv")
    plan = _plan(root, "dune.mkv", "dune.srt", "sample.mkv")
    assert _placed(plan) == [
        f"{NAME} - 1080p (2).mkv",
        f"{NAME} - 1080p (2).srt",
        "extras/sample (2).mkv",
    ]


def test_a_copy_of_unknown_quality_is_numbered(root):
    _write(root / NAME / f"{NAME}.mkv")
    assert _placed(_plan(root, "dune.mkv", release="Dune")) == [f"{NAME} - Copy 2.mkv"]


def test_a_movie_on_two_discs_stays_one_movie(root):
    plan = _plan(root, "Dune.2021.CD2.avi", "Dune.2021.CD1.avi", "Dune.2021.CD1.srt", "sample.avi")
    assert _placed(plan) == [
        f"{NAME} - 1080p-cd1.avi",
        f"{NAME} - 1080p-cd1.srt",
        f"{NAME} - 1080p-cd2.avi",
        "extras/sample.avi",
    ]


def test_two_qualities_of_one_episode_in_a_pack_both_stay(root):
    source = root / "Show.S01"
    names = ["Show.S01E01.1080p.mkv", "Show.S01E01.720p.mkv", "Show.S01E01.720p.x265.mkv"]
    plan = plan_rename(
        media_type=MediaType.SHOW,
        media_root=root,
        release_name=source.name,
        title="Show",
        year=2019,
        files=[MediaFile(path=source / name, size=1) for name in names],
    )
    assert _placed(plan) == [
        "Season 01/Show S01E01 - 1080p.mkv",
        "Season 01/Show S01E01 - 720p.mkv",
        "Season 01/Show S01E01 - 720p (2).mkv",
    ]


# --- the folder a title already has ---


def _title(path: str, tmdb_id: int | None = DUNE, media_type=MediaType.MOVIE) -> LibraryTitle:
    return LibraryTitle(
        item_id="1" * 32,
        media_type=media_type,
        title="Dune",
        tmdb_id=tmdb_id,
        path="F:\\Media\\" + path,
    )


def _find(root: Path, *titles: LibraryTitle, media_type=MediaType.MOVIE) -> Path | None:
    return existing_folder(
        titles, media_type=media_type, root=root, tmdb_id=DUNE, title="Dune", year=2021
    )


def test_a_movie_folder_that_can_hold_versions_is_used(root):
    video = _write(root / "Dune (2021)" / "Dune (2021).mkv")
    title = _title("Movies\\Dune (2021)\\Dune (2021).mkv")
    assert _find(root, title) == video.parent
    plan = _plan(root, "dune.mkv", folder=video.parent)
    assert _placed(plan) == ["Dune (2021) - 1080p.mkv"]


def test_a_movie_folder_with_release_names_is_not(root):
    _write(root / "Dune (2021) [1080p] [YTS]" / "Dune.2021.1080p.mkv")
    assert _find(root, _title("Movies\\Dune (2021) [1080p] [YTS]\\Dune.2021.1080p.mkv")) is None


def test_a_loose_movie_has_no_folder(root):
    _write(root / "Dune.mkv")
    assert _find(root, _title("Movies\\Dune.mkv")) is None


def test_a_show_keeps_its_folder_whatever_its_name(root):
    shows = root.parent / "Shows"
    folder = _write(shows / "Dune S01-S08 (1080p)" / "a.mkv").parent
    title = _title("Shows\\Dune S01-S08 (1080p)", media_type=MediaType.SHOW)
    assert _find(shows, title, media_type=MediaType.SHOW) == folder


def test_a_folder_jellyfin_has_not_listed_yet_is_found_by_name(root):
    folder = _write(root / NAME / f"{NAME} - 2160p.mkv").parent
    assert _find(root) == folder


def test_another_title_of_the_same_name_and_year_keeps_its_folder(root):
    _write(root / "Dune (2021)" / "Dune (2021).mkv")
    assert _find(root, _title("Movies\\Dune (2021)\\Dune (2021).mkv", tmdb_id=7)) is None


# --- through the pipeline ---


@pytest.fixture
def pipeline(store, watchlist, notices):
    torrent, jellyfin = AsyncMock(), AsyncMock()
    torrent.transfers.return_value = {"data": []}
    torrent.tmdb_detail.return_value = {"data": {"title": "Dune", "release_date": "2021-10-01"}}
    jellyfin.library_titles.return_value = LibraryTitlesResponse(titles=[])
    worker = PipelineWorker(
        store=store,
        torrent_client=torrent,
        jellyfin_client=jellyfin,
        watchlist=watchlist,
        notices=notices,
    )
    return worker, jellyfin


def _job(store, release: str, torrent_hash: str):
    return store.create_job(
        torrent_hash=torrent_hash,
        release_name=release,
        media_type=MediaType.MOVIE,
        tmdb_id=DUNE,
    )


async def _download(worker, store, root, release, text, torrent_hash):
    _write(staging_root(root) / release / "dune.mkv", text)
    _job(store, release, torrent_hash)
    return await worker.process(torrent_hash)


async def test_two_downloads_become_two_versions(root, store, pipeline):
    worker, _ = pipeline
    first = await _download(worker, store, root, "Dune.2021.2160p", "large", "a" * 40)
    second = await _download(worker, store, root, "Dune.2021.1080p", "small", "b" * 40)
    third = await _download(worker, store, root, "Dune.2021.1080p.x265", "another", "c" * 40)
    assert [Path(p).name for job in (first, second, third) for p in job.placed_paths] == [
        f"{NAME} - 2160p.mkv",
        f"{NAME} - 1080p.mkv",
        f"{NAME} - 1080p (2).mkv",
    ]
    assert Path(first.placed_paths[0]).read_text() == "large"
    assert Path(second.placed_paths[0]).read_text() == "small"


async def test_a_retry_finishes_its_own_copy(root, store, pipeline, monkeypatch):
    worker, _ = pipeline
    _write(root / NAME / f"{NAME} - 1080p.mkv", "someone else's")

    def interrupted(_src, dst):
        Path(dst).write_text("ha")
        raise PermissionError

    move = rename_module.shutil.move
    monkeypatch.setattr(rename_module.shutil, "move", interrupted)
    failed = await _download(worker, store, root, "Dune.2021.1080p", "whole", "a" * 40)
    assert failed.status is JobStatus.FAILED
    monkeypatch.setattr(rename_module.shutil, "move", move)
    done = await worker.process("a" * 40)
    assert done.status is JobStatus.DONE
    assert [Path(p).name for p in done.placed_paths] == [f"{NAME} - 1080p (2).mkv"]
    assert Path(done.placed_paths[0]).read_text() == "whole"
    assert (root / NAME / f"{NAME} - 1080p.mkv").read_text() == "someone else's"


async def test_a_lost_download_is_not_done_because_an_earlier_copy_is_there(root, store, pipeline):
    worker, _ = pipeline
    _write(root / NAME / f"{NAME} - 1080p.mkv")
    _job(store, "Dune.2021.720p", "a" * 40)
    assert (await worker.process("a" * 40)).status is JobStatus.FAILED


async def test_the_library_not_answering_does_not_stop_a_download(root, store, pipeline):
    worker, jellyfin = pipeline
    jellyfin.library_titles.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    job = await _download(worker, store, root, "Dune.2021.1080p", "x", "a" * 40)
    assert job.status is JobStatus.DONE


async def test_an_older_job_does_not_own_the_new_copy(root, store, pipeline):
    worker, _ = pipeline
    old = _write(root / "Dune (2021)" / "Dune (2021).mkv")
    older = _job(store, "x", "d" * 40)
    store.update_job(older.id, status=JobStatus.DONE, dest_path=str(old.parent))
    new = await _download(worker, store, root, "Dune.2021.1080p", "x", "a" * 40)
    assert new.dest_path == str(old.parent)
    assert store.get_job_by_id(older.id).placed_paths == [str(old)]

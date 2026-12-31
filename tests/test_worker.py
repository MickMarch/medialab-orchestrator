"""PipelineWorker tests: full advance, failure capture, idempotent retry."""

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from medialab_contracts import (
    STAGING_SUBDIR,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    MediaType,
    NoticeDetail,
    WatchlistAddRequest,
    WatchlistKind,
)

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import worker as worker_module
from medialab_orchestrator.services.rename import RenamePlan, dump_plan
from medialab_orchestrator.services.worker import PipelineWorker
from medialab_orchestrator.store import JobStatus, JobStore, WatchlistStore
from medialab_orchestrator.store.bot_people import BotPeopleStore
from medialab_orchestrator.store.notices import NoticeStore

HASH = "a" * 40
TV_RELEASE = "Show.Name.S01.1080p.GROUP"
SERIES = "Show Name (2019) [tmdbid-42]"
EPISODE = "Show Name S01E01 - 1080p.mkv"


@pytest.fixture
def worker(
    store: JobStore,
    watchlist: WatchlistStore,
    torrent_client: AsyncMock,
    jellyfin_client: AsyncMock,
    notices: NoticeStore,
) -> PipelineWorker:
    return PipelineWorker(
        store=store,
        watchlist=watchlist,
        torrent_client=torrent_client,
        jellyfin_client=jellyfin_client,
        notices=notices,
    )


def _seed_tv_job(store: JobStore, *, release: str = TV_RELEASE) -> None:
    store.create_job(
        torrent_hash=HASH,
        release_name=release,
        media_type=MediaType.SHOW,
        tmdb_id=42,
        status=JobStatus.DOWNLOADING,
    )


def _wire_downstream(
    torrent_client: AsyncMock, jellyfin_client: AsyncMock, *, host_subdir: str = "Shows"
) -> None:
    torrent_client.transfer_info.return_value = {
        "media_type": "show",
        "host_path": f"/media/{host_subdir}",
        "tmdb_id": 42,
    }
    # No content path known: the pipeline falls back to release_name for the folder.
    torrent_client.transfers.return_value = {"data": []}
    # torrent-downloader wraps the raw TMDB body under `data`.
    torrent_client.tmdb_detail.return_value = {
        "status": "success",
        "message": "",
        "data": {"name": "Show Name", "first_air_date": "2019-03-01"},
    }


class TestHappyPath:
    async def test_tv_runs_to_done(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
        tmp_path: Path,
        mocker,
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE).mkdir(parents=True)
        (
            tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE / "Show.Name.S01E01.1080p.mkv"
        ).write_text("ep")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert job.resolved_title == "Show Name"
        assert job.resolved_year == 2019
        assert job.dest_path == str(tmp_path / "Shows" / SERIES)
        assert job.placed_paths == [str(tmp_path / "Shows" / SERIES / "Season 01" / EPISODE)]
        torrent_client.remove_transfer.assert_awaited_once_with(HASH)
        assert job.seeding_removed_at is not None
        # The library root is registered once at setup, not per-download, so the
        # pipeline scans the already-covered path rather than registering it.
        jellyfin_client.register_path.assert_not_awaited()
        jellyfin_client.scan.assert_awaited_once()
        # The episode is placed and named; the emptied download folder is gone.
        episode = tmp_path / "Shows" / SERIES / "Season 01" / EPISODE
        assert episode.read_text() == "ep"
        assert not (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE).exists()

    async def test_pack_with_a_bonus_movie_places_episodes_and_the_extra(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
        tmp_path: Path,
        mocker,
        caplog,
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        pack = tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE
        (pack / "Final").mkdir(parents=True)
        (pack / "Show.Name.S01E01.1080p.mkv").write_text("ep")
        (pack / "Final" / "Show.Name.The.Movie.2023.mkv").write_text("movie")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)

        with caplog.at_level("WARNING"):
            job = await worker.process(HASH)

        series = tmp_path / "Shows" / SERIES
        assert job.status is JobStatus.DONE
        assert sorted(job.placed_paths) == sorted(
            [
                str(series / "Season 01" / EPISODE),
                str(series / "extras" / "Show.Name.The.Movie.2023.mkv"),
            ]
        )
        assert (series / "extras" / "Show.Name.The.Movie.2023.mkv").read_text() == "movie"
        assert not pack.exists()
        assert "Show.Name.The.Movie.2023.mkv" in caplog.text


class TestFailure:
    async def test_unparseable_episode_marks_failed(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
        tmp_path: Path,
        mocker,
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        bad = tmp_path / STAGING_SUBDIR / "Shows" / "Show.Name.NoSeason.1080p"
        bad.mkdir(parents=True)
        (bad / "Show.Name.Bonus.mkv").write_text("x")
        _seed_tv_job(store, release="Show.Name.NoSeason.1080p")
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert "RENAME" in (job.last_error or "")
        assert "Show.Name.Bonus.mkv" in (job.last_error or "")
        assert (bad / "Show.Name.Bonus.mkv").exists()
        assert job.attempts == 1
        jellyfin_client.register_path.assert_not_awaited()

    async def test_downstream_failure_marks_failed(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
    ):
        _seed_tv_job(store)
        torrent_client.transfers.return_value = {"data": []}
        torrent_client.remove_transfer.side_effect = AppException(
            status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="boom"
        )
        job = await worker.process(HASH)
        assert job.status is JobStatus.FAILED
        assert "STOP_SEEDING" in (job.last_error or "")


async def test_a_dismissed_download_that_finishes_stays_dismissed(
    worker: PipelineWorker, store: JobStore, torrent_client: AsyncMock
):
    _seed_tv_job(store)
    store.update_job(store.get_job_by_hash(HASH).id, status=JobStatus.DISMISSED)
    assert (await worker.process(HASH)).status is JobStatus.DISMISSED
    torrent_client.remove_transfer.assert_not_awaited()


class TestRetry:
    async def test_retry_after_fix_completes(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
        tmp_path: Path,
        mocker,
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        bad = tmp_path / STAGING_SUBDIR / "Shows" / "Show.Name.NoSeason.1080p"
        bad.mkdir(parents=True)
        (bad / "Show.Name.Bonus.mkv").write_text("x")
        _seed_tv_job(store, release="Show.Name.NoSeason.1080p")
        _wire_downstream(torrent_client, jellyfin_client)

        failed = await worker.process(HASH)
        assert failed.status is JobStatus.FAILED

        # Operator fixes the folder and file names; retry re-enters from STOP_SEEDING.
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE).mkdir(parents=True)
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE / "Show.Name.S01E01.mkv").write_text("x")
        store.update_job(store.get_job_by_hash(HASH).id, release_name=TV_RELEASE)
        recovered = await worker.process(HASH)
        assert recovered.status is JobStatus.DONE
        assert torrent_client.remove_transfer.await_count == 2  # re-ran the early step


class TestResolveMetaWithoutCache:
    async def test_missing_transfer_info_does_not_block_the_pipeline(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
        tmp_path: Path,
        mocker,
    ):
        # The downloader's hash cache is lost on every image rebuild; the job
        # already carries media_type and tmdb_id, so a 404 there is not fatal.
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE).mkdir(parents=True)
        (
            tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE / "Show.Name.S01E01.1080p.mkv"
        ).write_text("ep")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)
        torrent_client.transfer_info.return_value = None

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert job.source_path is None
        assert job.resolved_title == "Show Name"


class TestSourceRoot:
    async def test_stop_seeding_records_the_on_disk_root_from_content_path(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        on_disk = "Show.Name.S01.1080p.[GROUP]"  # display name differs from the folder
        (tmp_path / STAGING_SUBDIR / "Shows" / on_disk).mkdir(parents=True)
        (tmp_path / STAGING_SUBDIR / "Shows" / on_disk / "Show.Name.S01E01.mkv").write_text("ep")
        _seed_tv_job(store, release="Show Name S01 1080p [GROUP]")
        _wire_downstream(torrent_client, jellyfin_client)
        torrent_client.transfers.return_value = {
            "data": [{"hash": HASH, "content_path": f"F:\\Media\\Shows\\{on_disk}"}]
        }

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert job.source_path == on_disk
        assert (tmp_path / "Shows" / SERIES / "Season 01" / EPISODE).exists()
        assert job.last_error is None

    @pytest.mark.parametrize("stored", [None, "Show.Name.S01E08.x265-GRP.mkv"])
    async def test_a_single_file_in_a_folder_is_placed(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker, stored
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        folder = tmp_path / STAGING_SUBDIR / "Shows" / "Show.Name.S01E08.x265-GRP"
        folder.mkdir(parents=True)
        video = folder / "Show.Name.S01E08.x265-GRP.mkv"
        video.write_text("ep")
        _seed_tv_job(store, release="Show Name S01E08 x265")
        store.update_job(store.get_job_by_hash(HASH).id, source_path=stored)
        _wire_downstream(torrent_client, jellyfin_client)
        torrent_client.transfers.return_value = {
            "data": [
                {"hash": HASH, "content_path": f"/media/_incoming/Shows/{folder.name}/{video.name}"}
            ]
        }

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert job.source_path == folder.name
        assert [Path(path).read_text() for path in job.placed_paths] == ["ep"]
        assert not folder.exists()

    @pytest.mark.parametrize("stored", [None, "Show.Name.S01E08.mkv"])
    async def test_a_folder_another_torrent_still_writes_to_is_left_alone(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker, stored
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        folder = tmp_path / STAGING_SUBDIR / "Shows" / "Show Name S01"
        folder.mkdir(parents=True)
        names = ["Show.Name.S01E08.mkv", "Show.Name.S01E09.mkv"]
        for name in names:
            (folder / name).write_text(name)
        _seed_tv_job(store, release="Show Name S01E08")
        store.update_job(store.get_job_by_hash(HASH).id, source_path=stored)
        _wire_downstream(torrent_client, jellyfin_client)
        torrent_client.transfers.return_value = {
            "data": [
                {"hash": owner, "content_path": f"/media/_incoming/Shows/{folder.name}/{name}"}
                for owner, name in zip((HASH, "f" * 40), names, strict=True)
            ]
        }

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert sorted(f.name for f in folder.iterdir()) == names

    async def test_the_folder_of_another_job_is_not_taken(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        folder = tmp_path / STAGING_SUBDIR / "Shows" / "Other"
        folder.mkdir(parents=True)
        (folder / "episode.S01E01.mkv").write_text("other")
        store.create_job(
            torrent_hash="f" * 40, release_name="Other", media_type=MediaType.SHOW, tmdb_id=7
        )
        _seed_tv_job(store, release="Show Name S01E01")
        store.update_job(store.get_job_by_hash(HASH).id, source_path="episode.S01E01.mkv")
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert (folder / "episode.S01E01.mkv").exists()

    async def test_a_file_that_two_folders_hold_is_not_guessed(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        name = "Show.Name.S01E08.mkv"
        for folder in ("one", "two"):
            (tmp_path / STAGING_SUBDIR / "Shows" / folder).mkdir(parents=True)
            (tmp_path / STAGING_SUBDIR / "Shows" / folder / name).write_text(folder)
        _seed_tv_job(store, release="Show Name S01E08")
        store.update_job(store.get_job_by_hash(HASH).id, source_path=name)
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert job.source_path == name

    async def test_a_download_without_a_video_is_kept_and_reported(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        name = "Show Name S01E08 1080p WEB H264-GRP.exe"
        fake = tmp_path / STAGING_SUBDIR / "Shows" / name
        fake.parent.mkdir(parents=True)
        fake.write_text("not a video")
        _seed_tv_job(store, release=name)
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert "No video file" in (job.last_error or "") and name in (job.last_error or "")
        assert fake.exists()
        jellyfin_client.scan.assert_not_awaited()

    async def test_missing_source_folder_fails_loudly(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        _seed_tv_job(store, release="Not.On.Disk.S01")
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert ErrorCode.SOURCE_NOT_FOUND.value not in (
            job.last_error or ""
        )  # detail text, not code
        assert "Download folder not found" in (job.last_error or "")
        jellyfin_client.scan.assert_not_awaited()

    async def test_retry_after_completed_move_is_done_not_missing(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        # Files already placed by an earlier run; the download folder is gone.
        placed = tmp_path / "Shows" / "Show Name (2019)" / "Season 01"
        placed.mkdir(parents=True)
        (placed / "Show Name S01E01.mkv").write_text("ep")
        _seed_tv_job(store)
        [seeded] = store.list_jobs()
        source = tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE
        moves = ((source / "Show.Name.S01E01.1080p.mkv", placed / "Show Name S01E01.mkv"),)
        plan = RenamePlan(source=source, scan_dir=placed.parent, moves=moves)
        store.update_job(seeded.id, rename_plan=dump_plan(plan), placed_paths=[str(moves[0][1])])
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        jellyfin_client.scan.assert_awaited_once()

    async def test_done_clears_a_stale_last_error(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE).mkdir(parents=True)
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE / "Show.Name.S01E01.mkv").write_text("ep")
        _seed_tv_job(store)
        store.update_job(store.get_job_by_hash(HASH).id, status=JobStatus.FAILED, last_error="old")
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert job.last_error is None


class TestLockedSource:
    async def test_locked_source_fails_the_job_instead_of_done(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE).mkdir(parents=True)
        (tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE / "Show.Name.S01E01.mkv").write_text("ep")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)
        mocker.patch.object(
            worker_module,
            "apply_plan",
            side_effect=worker_module.RenameIncompleteError("still present: Show.Name.S01E01.mkv"),
        )

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert "RENAME" in (job.last_error or "")
        assert "Show.Name.S01E01.mkv" in (job.last_error or "")
        jellyfin_client.scan.assert_not_awaited()


class TestStagingSource:
    async def test_download_under_staging_is_placed_into_the_library(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        staged = tmp_path / "_incoming" / "Shows" / TV_RELEASE
        staged.mkdir(parents=True)
        (staged / "Show.Name.S01E01.mkv").write_text("ep")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        episode = tmp_path / "Shows" / SERIES / "Season 01" / EPISODE
        assert episode.read_text() == "ep"
        assert not staged.exists()

    async def test_legacy_download_in_the_library_root_still_works(
        self, worker, store, torrent_client, jellyfin_client, tmp_path, mocker
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        legacy = tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE
        legacy.mkdir(parents=True)
        (legacy / "Show.Name.S01E01.mkv").write_text("ep")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert not legacy.exists()


def _seed_job_at_scan(store: JobStore, *, tmdb_id: int, media_type: MediaType) -> None:
    job = store.create_job(
        torrent_hash=HASH,
        release_name=TV_RELEASE,
        media_type=media_type,
        tmdb_id=tmdb_id,
        status=JobStatus.DOWNLOADING,
    )
    store.update_job(job.id, status=JobStatus.SCAN, dest_path="/media/Shows/Show Name (2019)")


def _wish(watchlist: WatchlistStore, media_type: MediaType, tmdb_id: int) -> None:
    watchlist.add(media_type, tmdb_id, WatchlistAddRequest(title=f"title {tmdb_id}"))


class TestWatchlistCleanupOnDone:
    async def test_done_leaves_a_followed_show(
        self, worker: PipelineWorker, store: JobStore, watchlist: WatchlistStore
    ):
        _wish(watchlist, MediaType.SHOW, 42)
        watchlist.follow(42, FollowRequest(start=FollowStart(mode=FollowStartMode.NEW_ONLY)))
        _seed_job_at_scan(store, tmdb_id=42, media_type=MediaType.SHOW)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert {key: mark.kind for key, mark in watchlist.marks(MediaType.SHOW).items()} == {
            42: WatchlistKind.FOLLOWING
        }

    async def test_done_removes_the_matching_watchlist_row_only(
        self, worker: PipelineWorker, store: JobStore, watchlist: WatchlistStore
    ):
        _wish(watchlist, MediaType.SHOW, 42)
        _wish(watchlist, MediaType.MOVIE, 42)
        _wish(watchlist, MediaType.SHOW, 7)
        _seed_job_at_scan(store, tmdb_id=42, media_type=MediaType.SHOW)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert set(watchlist.marks(MediaType.SHOW)) == {42, 7}
        assert set(watchlist.marks(MediaType.MOVIE)) == {42}

    async def test_orphan_job_touches_nothing(
        self, worker: PipelineWorker, store: JobStore, watchlist: WatchlistStore, mocker
    ):
        _wish(watchlist, MediaType.SHOW, 42)
        remove = mocker.spy(watchlist, "remove")
        _seed_job_at_scan(store, tmdb_id=0, media_type=MediaType.SHOW)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        remove.assert_not_called()
        assert {key: mark.kind for key, mark in watchlist.marks(MediaType.SHOW).items()} == {
            42: WatchlistKind.SAVED
        }

    async def test_watchlist_failure_does_not_fail_the_job(
        self, worker: PipelineWorker, store: JobStore, watchlist: WatchlistStore, mocker
    ):
        mocker.patch.object(watchlist, "get", side_effect=sqlite3.OperationalError("locked"))
        _seed_job_at_scan(store, tmdb_id=42, media_type=MediaType.MOVIE)

        job = await worker.process(HASH)

        assert job.status is JobStatus.DONE
        assert job.last_error is None


class TestNumberingAtRename:
    async def test_numbering_unavailable_fails_the_job_without_moving_files(
        self,
        worker: PipelineWorker,
        store: JobStore,
        torrent_client: AsyncMock,
        jellyfin_client: AsyncMock,
        tmp_path: Path,
        mocker,
    ):
        mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
        folder = tmp_path / STAGING_SUBDIR / "Shows" / TV_RELEASE
        folder.mkdir(parents=True)
        (folder / "Show.Name.S03E01.1080p.mkv").write_text("ep")
        _seed_tv_job(store)
        _wire_downstream(torrent_client, jellyfin_client)
        torrent_client.show_numbering.side_effect = RuntimeError("down")

        job = await worker.process(HASH)

        assert job.status is JobStatus.FAILED
        assert ErrorCode.DOWNSTREAM_UNAVAILABLE.value in (job.last_error or "") or "numbering" in (
            job.last_error or ""
        )
        assert (folder / "Show.Name.S03E01.1080p.mkv").exists()


async def test_a_finished_job_leaves_a_message(
    worker: PipelineWorker,
    store: JobStore,
    notices: NoticeStore,
    bot_people: BotPeopleStore,
    mocker,
) -> None:
    mocker.patch.object(worker_module.config, "media_notice_detail", NoticeDetail.FULL)
    bot_people.seen("1", "mick", "Mick")
    bot_people.approve("1")
    job = store.create_job(
        torrent_hash=HASH, release_name=TV_RELEASE, media_type=MediaType.SHOW, tmdb_id=1, season=1
    )
    store.update_job(job.id, status=JobStatus.SCAN, resolved_title="Show Name")
    await worker._run_step(store.get_job_by_id(job.id))
    [_hello, ready] = notices.hand_out(NoticeDetail.FULL)
    assert ready.content == "Show Name Season 1 is ready to watch"

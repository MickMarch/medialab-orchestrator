"""Movies that download automatically: when, for what, and what follows."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from medialab_contracts import (
    EpisodeNumber,
    LibraryFile,
    LibraryFilesResponse,
    LibraryTitle,
    LibraryTitlesResponse,
    LibraryTmdbIdsResponse,
    MediaType,
    MovieAvailability,
    MovieFollowRequest,
    MovieQuality,
    MovieStage,
    NoticeDetail,
    NoticeOutcome,
    NoticeResult,
    ReleaseQuality,
    ShowNumbering,
    WatchlistAddRequest,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services.copies import LibraryCopies
from medialab_orchestrator.services.movies import (
    is_out_at_home,
    note_finished,
    retry,
    wanted_quality,
    with_stage,
)
from medialab_orchestrator.services.notify import Arrival
from medialab_orchestrator.services.rename import is_certainly_cam
from medialab_orchestrator.store import JobStatus, ReplacedFile, Verdict
from medialab_orchestrator.store.watchlist import MovieJobs

DUNE = 438631
TODAY = datetime.now(UTC).date()
PAST, FUTURE = TODAY - timedelta(days=10), TODAY + timedelta(days=10)
FALLBACK_DAYS = 180
LONG_AGO = TODAY - timedelta(days=FALLBACK_DAYS)
UNRELEASED = MovieAvailability(cinema_date=FUTURE)
IN_CINEMAS = MovieAvailability(cinema_date=PAST, home_date=FUTURE)
AT_HOME = MovieAvailability(cinema_date=PAST, home_date=PAST)
HOME_NAME, CAM_NAME = "Dune.2021.1080p.WEB-DL", "Dune.2021.1080p.HDCAM"
HOST = "F:\\Media\\Movies\\"
FOLDER = "Dune (2021) [tmdbid-438631]"
BASE = f"/api/v1/watchlist/movie/{DUNE}"
DOWNLOAD = {"source_url": "magnet:?xt=urn:btih:abc", "media_type": "movie", "tmdb_id": DUNE}
BEST = {"media_type": "movie", "tmdb_id": DUNE, "title": "Dune", "year": 2021}


def _detail(released: str) -> dict:
    return {"data": {"title": "Dune", "release_date": released}}


def _pick(name: str, resolution: str = "1080p") -> dict:
    return {
        "fileName": name,
        "fileUrl": f"magnet:?xt=urn:btih:{name}",
        "fileSize": 3_000_000_000,
        "nbSeeders": 90,
        "resolution": resolution,
    }


@pytest.fixture
def movies(context, torrent_client, jellyfin_client):
    torrent_client.movie_availability.return_value = AT_HOME
    torrent_client.pick_torrent.return_value = _pick(HOME_NAME)
    torrent_client.tmdb_detail.return_value = _detail("2021-10-22")
    torrent_client.download.side_effect = lambda **_: {"torrent_hash": f"{_next():040x}"}
    jellyfin_client.library_titles.return_value = LibraryTitlesResponse(titles=[])
    return context.follow_poller.movies


_COUNT = [0]


def _next() -> int:
    _COUNT[0] += 1
    return _COUNT[0]


@pytest.fixture
def follow(watchlist):
    def follow(quality: MovieQuality = MovieQuality.HOME) -> None:
        watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune", year="2021"))
        watchlist.follow_movie(DUNE, MovieFollowRequest(quality=quality))

    return follow


class Disk:
    def __init__(self, root: Path, jellyfin) -> None:
        self.root, self.jellyfin = root / "Movies" / FOLDER, jellyfin
        self.root.mkdir(parents=True)
        (root / "Movies" / "Other").mkdir()

    def add(self, *names: str) -> list[str]:
        for name in names:
            (self.root / name).write_text(name)
        self.listed()
        return [str(self.root / name) for name in names]

    def listed(self) -> None:
        """Jellyfin lists what is there."""
        title = LibraryTitle(
            item_id="1" * 32,
            media_type=MediaType.MOVIE,
            title="Dune",
            tmdb_id=DUNE,
            path=HOST + FOLDER,
        )
        files = [
            LibraryFile(path=f"{HOST}{FOLDER}\\{p.name}", size_bytes=p.stat().st_size)
            for p in sorted(self.root.glob("*.mkv"))
        ]
        self.jellyfin.library_titles.side_effect = None
        self.jellyfin.library_titles.return_value = LibraryTitlesResponse(titles=[title])
        self.jellyfin.library_title_files.return_value = LibraryFilesResponse(
            title=title, files=files
        )

    def names(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir()) if self.root.is_dir() else []


@pytest.fixture
def disk(movies, tmp_path, jellyfin_client, mocker) -> Disk:
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    mocker.patch.object(config, "media_host_dir", "F:/Media")
    return Disk(tmp_path, jellyfin_client)


def _names(job) -> list[str]:
    return [Path(file.path).name for file in job.replaces]


def _down() -> AppException:
    return AppException(status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down")


def _stage(watchlist, store) -> MovieStage:
    return with_stage(watchlist.get(MediaType.MOVIE, DUNE), watchlist, store).movie.stage


# --- when ---


@pytest.mark.parametrize(
    ("availability", "quality", "has_cam", "wanted"),
    [
        (MovieAvailability(), MovieQuality.CAM_FIRST, False, None),
        (UNRELEASED, MovieQuality.HOME, False, None),
        (UNRELEASED, MovieQuality.CAM_FIRST, False, None),
        (IN_CINEMAS, MovieQuality.HOME, False, None),
        (IN_CINEMAS, MovieQuality.CAM_FIRST, False, ReleaseQuality.CAPTURE),
        (IN_CINEMAS, MovieQuality.CAM_FIRST, True, None),
        (AT_HOME, MovieQuality.HOME, False, ReleaseQuality.HOME),
        (AT_HOME, MovieQuality.CAM_FIRST, False, ReleaseQuality.HOME),
        (AT_HOME, MovieQuality.CAM_FIRST, True, ReleaseQuality.HOME),
    ],
)
def test_wanted_quality(availability, quality, has_cam, wanted):
    got = wanted_quality(
        availability, quality, has_cam=has_cam, today=TODAY, fallback_days=FALLBACK_DAYS
    )
    assert got is wanted


@pytest.mark.parametrize(
    ("cinema", "home", "out"),
    [
        (LONG_AGO, None, True),
        (LONG_AGO + timedelta(days=1), None, False),
        (LONG_AGO, FUTURE, False),
        (None, TODAY, True),
        (None, None, False),
    ],
)
def test_out_at_home(cinema: date | None, home: date | None, out: bool):
    dates = MovieAvailability(cinema_date=cinema, home_date=home)
    assert is_out_at_home(dates, TODAY, FALLBACK_DAYS) is out


async def test_home_release_is_searched_and_submitted(movies, follow, torrent_client, store):
    follow()
    assert await movies.check(DUNE) == [HOME_NAME]
    call = torrent_client.pick_torrent.await_args
    assert call.args == ("Dune 2021",)
    assert call.kwargs["quality"] is ReleaseQuality.HOME
    assert (call.kwargs["title"], call.kwargs["year"]) == ("Dune", 2021)
    assert call.kwargs["fallback"] is None
    assert [job.replaces for job in store.list_jobs()] == [[]]


async def test_nothing_is_searched_before_the_home_release(
    movies, follow, torrent_client, watchlist, store
):
    follow()
    torrent_client.movie_availability.return_value = IN_CINEMAS
    await movies.tick()
    torrent_client.pick_torrent.assert_not_awaited()
    assert _stage(watchlist, store) is MovieStage.WAITING
    assert watchlist.get(MediaType.MOVIE, DUNE).movie.availability == IN_CINEMAS


async def test_a_movie_tmdb_does_not_have_waits(movies, follow, torrent_client):
    follow()
    torrent_client.movie_availability.side_effect = AppException(
        status_code=404, code=ErrorCode.TMDB_NOT_FOUND, detail="no"
    )
    assert await movies.check(DUNE) == []
    torrent_client.pick_torrent.assert_not_awaited()


async def test_paused_and_recently_checked_movies_are_skipped(
    movies, follow, torrent_client, watchlist
):
    follow()
    watchlist.set_paused(MediaType.MOVIE, DUNE, True)
    await movies.tick()
    torrent_client.movie_availability.assert_not_awaited()
    watchlist.set_paused(MediaType.MOVIE, DUNE, False)
    torrent_client.pick_torrent.return_value = None
    await movies.tick()
    await movies.tick()
    torrent_client.pick_torrent.assert_awaited_once()


async def test_an_unreachable_library_downloads_nothing(
    movies, follow, torrent_client, jellyfin_client, watchlist
):
    follow()
    jellyfin_client.library_titles.side_effect = _down()
    await movies.tick()
    torrent_client.pick_torrent.assert_not_awaited()
    assert watchlist.get(MediaType.MOVIE, DUNE).movie.last_checked_at is None


async def test_a_movie_in_the_library_leaves_the_list(
    movies, follow, disk, torrent_client, watchlist
):
    follow()
    disk.add("Dune.720p.mkv")
    await movies.tick()
    torrent_client.pick_torrent.assert_not_awaited()
    assert watchlist.get(MediaType.MOVIE, DUNE) is None


@pytest.mark.parametrize("change", ["stop", "pause", "options", "by_hand"])
async def test_a_change_during_the_search_wins(
    movies, follow, torrent_client, watchlist, store, change
):
    follow()

    async def pick(*_args, **_kwargs):
        if change == "stop":
            watchlist.remove(MediaType.MOVIE, DUNE)
        elif change == "pause":
            watchlist.set_paused(MediaType.MOVIE, DUNE, True)
        elif change == "options":
            watchlist.follow_movie(DUNE, MovieFollowRequest(resolution="720p"))
        else:
            store.create_job(release_name="x", media_type=MediaType.MOVIE, tmdb_id=DUNE)
        return _pick(HOME_NAME)

    torrent_client.pick_torrent.side_effect = pick
    assert await movies.check(DUNE) == []
    torrent_client.download.assert_not_awaited()


# --- no repeats ---


@pytest.mark.parametrize(
    ("status", "stage"),
    [
        (JobStatus.DOWNLOADING, MovieStage.DOWNLOADING),
        (JobStatus.FAILED, MovieStage.DOWNLOADING),
        (JobStatus.NEEDS_ATTENTION, MovieStage.STOPPED),
        (JobStatus.DELETED, MovieStage.STOPPED),
        (JobStatus.DISMISSED, MovieStage.STOPPED),
    ],
)
async def test_a_submitted_movie_is_not_searched_again(
    movies, follow, torrent_client, watchlist, store, status, stage
):
    follow()
    await movies.check(DUNE)
    store.update_job(store.list_jobs()[0].id, status=status)
    assert await movies.check(DUNE) == []
    torrent_client.pick_torrent.assert_awaited_once()
    assert _stage(watchlist, store) is stage


async def test_a_refused_download_stops_until_retried(
    movies, follow, torrent_client, watchlist, store, app_client
):
    follow()
    torrent_client.download.side_effect = _down()
    await movies.tick()
    assert _stage(watchlist, store) is MovieStage.STOPPED
    await movies.tick()
    assert len(store.list_jobs()) == 1
    assert app_client.post(f"{BASE}/retry").json()["movie"]["stage"] == "searching"


async def test_a_download_started_by_hand_is_adopted(
    movies, follow, torrent_client, watchlist, store
):
    follow()
    job = store.create_job(release_name="x", media_type=MediaType.MOVIE, tmdb_id=DUNE)
    assert await movies.check(DUNE) == []
    assert watchlist.movie_jobs(DUNE) == MovieJobs(job.id, None)


async def test_a_finished_job_missed_by_a_restart_is_settled(
    movies, follow, torrent_client, watchlist, store
):
    follow()
    await movies.check(DUNE)
    store.update_job(store.list_jobs()[0].id, status=JobStatus.DONE)
    assert await movies.check(DUNE) == []
    assert watchlist.get(MediaType.MOVIE, DUNE) is None


# --- the recording ---


async def _with_cam(movies, follow, disk, torrent_client, watchlist, store, file: str):
    follow(MovieQuality.CAM_FIRST)
    torrent_client.movie_availability.return_value = IN_CINEMAS
    torrent_client.pick_torrent.return_value = _pick(CAM_NAME)
    assert await movies.check(DUNE) == [CAM_NAME]
    assert torrent_client.pick_torrent.await_args.kwargs["quality"] is ReleaseQuality.CAPTURE
    assert torrent_client.pick_torrent.await_args.kwargs["fallback"] is True
    assert _stage(watchlist, store) is MovieStage.DOWNLOADING
    cam = store.list_jobs()[0]
    cam = store.update_job(cam.id, status=JobStatus.DONE, placed_paths=disk.add(file))
    cam = movies._copies.note_finished(cam)
    note_finished(watchlist, cam)
    return cam


@pytest.mark.parametrize("file", ["Dune - CAM.mkv", "Dune.mkv"])
async def test_the_home_release_replaces_the_recording(
    movies, follow, disk, torrent_client, watchlist, store, context, file
):
    cam = await _with_cam(movies, follow, disk, torrent_client, watchlist, store, file)
    assert _stage(watchlist, store) is MovieStage.HAS_CAM
    assert await movies.check(DUNE) == []

    torrent_client.movie_availability.return_value = AT_HOME
    torrent_client.pick_torrent.return_value = _pick(HOME_NAME)
    assert await movies.check(DUNE) == [HOME_NAME]
    assert _stage(watchlist, store) is MovieStage.REPLACING
    job = store.list_jobs()[0]
    assert _names(job) == [file]

    copies = context.follow_poller.copies
    await copies.replace_old(job)
    assert disk.names() == [file], "nothing goes before the new one is in"

    job = store.update_job(job.id, status=JobStatus.DONE, placed_paths=disk.add("Dune - 1080p.mkv"))
    note_finished(watchlist, job)
    await copies.replace_old(job)
    assert disk.names() == ["Dune - 1080p.mkv"]
    assert store.get_job_by_id(job.id).replaces == []
    assert watchlist.get(MediaType.MOVIE, DUNE) is None
    assert cam.id != job.id


async def test_a_failed_home_release_keeps_the_recording(
    movies, follow, disk, torrent_client, watchlist, store
):
    cam = await _with_cam(movies, follow, disk, torrent_client, watchlist, store, "Dune.mkv")
    torrent_client.movie_availability.return_value = AT_HOME
    torrent_client.pick_torrent.return_value = _pick(HOME_NAME)
    await movies.check(DUNE)
    store.update_job(store.list_jobs()[0].id, status=JobStatus.NEEDS_ATTENTION)
    assert _stage(watchlist, store) is MovieStage.STOPPED
    assert disk.names() == ["Dune.mkv"]
    retry(watchlist, store, DUNE)
    assert watchlist.movie_jobs(DUNE) == MovieJobs(None, cam.id)
    assert await movies.check(DUNE) == [HOME_NAME]


async def test_a_deleted_recording_is_not_fetched_again(
    movies, follow, disk, torrent_client, watchlist, store
):
    cam = await _with_cam(movies, follow, disk, torrent_client, watchlist, store, "Dune.mkv")
    store.update_job(cam.id, status=JobStatus.DELETED)
    assert _stage(watchlist, store) is MovieStage.STOPPED
    assert await movies.check(DUNE) == []


# --- replacing ---


@pytest.fixture
def replacing(disk, store):
    """A finished download that replaces ``old``."""

    def make(old: str, new: str = "Dune - 1080p.mkv"):
        placed = disk.add(new)
        job = store.create_job(
            release_name=HOME_NAME,
            media_type=MediaType.MOVIE,
            tmdb_id=DUNE,
            replaces=[ReplacedFile.of(disk.root / old)],
        )
        return store.update_job(job.id, status=JobStatus.DONE, placed_paths=placed)

    return make


async def test_nothing_is_replaced_when_the_new_file_is_missing(context, disk, replacing, store):
    disk.add("Dune - CAM.mkv")
    job = replacing("Dune - CAM.mkv")
    (disk.root / "Dune - 1080p.mkv").unlink()
    await context.follow_poller.copies.replace_old(job)
    assert disk.names() == ["Dune - CAM.mkv"]
    assert store.get_job_by_id(job.id).replaces == job.replaces


async def test_the_new_file_is_never_the_one_replaced(context, disk, replacing, store):
    job = replacing("Dune - 1080p.mkv")
    await context.follow_poller.copies.replace_old(job)
    assert disk.names() == ["Dune - 1080p.mkv"]
    assert store.get_job_by_id(job.id).replaces == []


async def test_other_versions_and_their_subtitles_stay(context, disk, replacing):
    disk.add("Dune - CAM.mkv", "Dune - 2160p.mkv")
    (disk.root / "Dune - CAM.en.srt").write_text("s")
    (disk.root / "Dune - 2160p.en.srt").write_text("s")
    await context.follow_poller.copies.replace_old(replacing("Dune - CAM.mkv"))
    assert disk.names() == ["Dune - 1080p.mkv", "Dune - 2160p.en.srt", "Dune - 2160p.mkv"]


async def test_a_replacement_jellyfin_cannot_do_now_is_done_by_the_poll(
    context, disk, replacing, store, jellyfin_client
):
    disk.add("Dune - CAM.mkv")
    job = replacing("Dune - CAM.mkv")
    jellyfin_client.library_titles.side_effect = _down()
    await context.follow_poller.copies.replace_old(job)
    assert store.get_job_by_id(job.id).replaces == job.replaces
    disk.listed()
    await context.follow_poller.tick()
    assert disk.names() == ["Dune - 1080p.mkv"]


# --- a copy is there already ---


@pytest.mark.parametrize(
    ("existing", "status", "replaced"),
    [
        (None, 202, ["Dune - CAM.mkv"]),
        ("keep", 202, ["Dune - CAM.mkv"]),
        ("replace", 202, ["Dune - 720p.mkv", "Dune - CAM.mkv"]),
        ("ask", 409, None),
    ],
)
def test_download_with_copies(app_client, disk, store, existing, status, replaced):
    disk.add("Dune - CAM.mkv", "Dune - 720p.mkv")
    body = DOWNLOAD | ({"existing": existing} if existing else {})
    response = app_client.post("/api/v1/download", json=body)
    assert response.status_code == status
    if replaced is None:
        assert response.json()["code"] == "COPY_IN_LIBRARY"
        assert store.list_jobs() == []
    else:
        job = store.list_jobs()[0]
        assert _names(job) == replaced


def test_only_a_recording_is_replaced_without_asking(app_client, disk, store):
    disk.add("Dune - CAM.mkv")
    body = DOWNLOAD | {"existing": "ask"}
    assert app_client.post("/api/v1/download", json=body).status_code == 202
    assert len(store.list_jobs()[0].replaces) == 1


@pytest.mark.parametrize(("existing", "status"), [("ask", 202), ("replace", 502)])
def test_download_when_the_library_is_unreachable(
    app_client, movies, jellyfin_client, existing, status
):
    jellyfin_client.library_titles.side_effect = _down()
    response = app_client.post("/api/v1/download", json=DOWNLOAD | {"existing": existing})
    assert response.status_code == status


def test_a_download_by_hand_of_a_listed_movie_counts(app_client, movies, follow, watchlist, store):
    follow()
    app_client.post("/api/v1/download", json=DOWNLOAD)
    assert watchlist.movie_jobs(DUNE).job_id == store.list_jobs()[0].id


# --- one tap ---


def test_best_download_at_the_preferred_resolution(app_client, movies, torrent_client, store):
    body = app_client.post("/api/v1/download/best", json=BEST).json()
    assert body["release_name"] == HOME_NAME
    assert body["job_id"] == store.list_jobs()[0].id
    assert body["offer"] is None
    call = torrent_client.pick_torrent.await_args.kwargs
    assert (call["resolution"], call["fallback"]) == ("1080p", False)
    assert "min_seeders" not in call


def test_best_download_offers_a_lower_one_and_starts_nothing(
    app_client, movies, torrent_client, store
):
    torrent_client.pick_torrent.side_effect = [None, _pick(HOME_NAME, "720p")]
    body = app_client.post("/api/v1/download/best", json=BEST).json()
    assert body["job_id"] is None
    assert (body["offer"]["resolution"], body["resolution"]) == ("720p", "1080p")
    assert store.list_jobs() == []


def test_best_download_finds_nothing(app_client, movies, torrent_client):
    torrent_client.pick_torrent.return_value = None
    body = app_client.post("/api/v1/download/best", json=BEST).json()
    assert (body["job_id"], body["offer"]) == (None, None)


def test_best_download_uses_the_resolution_of_the_listed_movie(
    app_client, movies, watchlist, torrent_client
):
    watchlist.add(MediaType.MOVIE, DUNE, WatchlistAddRequest(title="Dune"))
    watchlist.follow_movie(DUNE, MovieFollowRequest(resolution="720p"))
    app_client.post("/api/v1/download/best", json=BEST)
    assert torrent_client.pick_torrent.await_args.kwargs["resolution"] == "720p"


def test_best_download_asks_first(app_client, disk, torrent_client):
    disk.add("Dune - 720p.mkv")
    response = app_client.post("/api/v1/download/best", json=BEST)
    assert (response.status_code, response.json()["code"]) == (409, "COPY_IN_LIBRARY")
    torrent_client.pick_torrent.assert_not_awaited()


def test_best_download_of_a_whole_show_is_refused(app_client, movies):
    response = app_client.post("/api/v1/download/best", json=BEST | {"media_type": "show"})
    assert response.status_code == 422


# --- routes ---


def test_movie_routes(app_client, unauthed_client, movies, follow, torrent_client, watchlist):
    torrent_client.pick_torrent.return_value = None
    options = {"quality": "cam_first", "resolution": "720p"}
    assert app_client.put(f"{BASE}/follow", json=options).status_code == 404
    follow()
    body = app_client.put(f"{BASE}/follow", json=options).json()["movie"]
    assert (body["quality"], body["resolution"], body["paused"]) == ("cam_first", "720p", False)
    paused = app_client.post(f"{BASE}/follow/pause").json()["movie"]
    assert paused["paused"] is True
    listed = app_client.post("/api/v1/watchlist/movie/resume-all").json()["items"]
    assert [item["movie"]["paused"] for item in listed] == [False]
    assert app_client.post(f"{BASE}/follow/resume").status_code == 200
    assert app_client.post(f"{BASE}/follow/check").json()["submitted"] == []
    listed = app_client.get("/api/v1/watchlist").json()["items"]
    assert listed[0]["movie"]["stage"] in {"searching", "waiting"}
    assert app_client.delete(f"{BASE}/follow").status_code == 204
    assert watchlist.get(MediaType.MOVIE, DUNE) is None
    assert app_client.post(f"{BASE}/retry").status_code == 404
    assert app_client.post(f"{BASE}/follow/check").status_code == 404
    assert unauthed_client.post(f"{BASE}/retry").status_code == 403
    assert unauthed_client.post("/api/v1/download/best", json=BEST).status_code == 403


async def test_new_options_leave_a_paused_movie_paused(movies, watchlist, follow, torrent_client):
    follow()
    watchlist.set_paused(MediaType.MOVIE, DUNE, True)
    item = watchlist.follow_movie(DUNE, MovieFollowRequest(quality=MovieQuality.CAM_FIRST))
    assert item.movie.paused and item.movie.quality is MovieQuality.CAM_FIRST
    await movies.tick()
    torrent_client.download.assert_not_awaited()


@pytest.mark.parametrize("path", ["/api/v1/download", "/api/v1/download/best"])
def test_a_release_that_a_job_has_is_not_downloaded_again(
    app_client, movies, store, torrent_client, path
):
    known = "ab" * 20
    owner = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    store.stamp_hash(owner.id, known)
    source = f"magnet:?xt=urn:btih:{known.upper()}&dn=Dune"
    torrent_client.pick_torrent.return_value = _pick(HOME_NAME) | {"fileUrl": source}
    body = BEST if path.endswith("best") else DOWNLOAD | {"source_url": source}
    response = app_client.post(path, json=body)
    assert (response.status_code, response.json()["code"]) == (409, "ALREADY_DOWNLOADED")
    assert HOME_NAME in response.json()["detail"]
    torrent_client.download.assert_not_awaited()


def test_a_torrent_file_of_a_known_release_is_refused_once_its_hash_is_known(
    app_client, movies, store, torrent_client
):
    owner = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    store.stamp_hash(owner.id, "ab" * 20)
    torrent_client.download.side_effect = None
    torrent_client.download.return_value = {"torrent_hash": "ab" * 20}
    body = DOWNLOAD | {"source_url": "https://tracker.example/dune.torrent"}
    assert app_client.post("/api/v1/download", json=body).status_code == 409


async def test_a_known_release_stops_the_movie_until_retry(
    movies, watchlist, store, follow, torrent_client
):
    follow()
    owner = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    store.stamp_hash(owner.id, "ab" * 20)
    store.update_job(owner.id, status=JobStatus.DONE)
    pick = _pick(HOME_NAME) | {"fileUrl": f"magnet:?xt=urn:btih:{'ab' * 20}"}
    torrent_client.pick_torrent.return_value = pick
    await movies.tick()
    torrent_client.download.assert_not_awaited()
    item = with_stage(watchlist.get(MediaType.MOVIE, DUNE), watchlist, store)
    assert item.movie.stage is MovieStage.STOPPED


# --- what the review found ---


async def test_another_file_that_took_the_name_is_not_replaced(context, disk, replacing):
    disk.add("Dune - CAM.mkv")
    job = replacing("Dune - CAM.mkv")
    (disk.root / "Dune - CAM.mkv").write_text("a different film altogether")
    disk.listed()
    await context.follow_poller.copies.replace_old(job)
    assert disk.names() == ["Dune - 1080p.mkv", "Dune - CAM.mkv"]


@pytest.mark.parametrize("other", ["Score.flac", "Dune 2.rar", "notes.pdf"])
async def test_replacing_leaves_files_that_are_not_the_movie(
    context, disk, store, jellyfin_client, other
):
    (disk.root / "old").mkdir()
    old = disk.root / "old" / "Dune.mkv"
    old.write_text("old")
    (disk.root / "old" / other).write_text("mine")
    placed = disk.add("Dune - 1080p.mkv")
    listed = jellyfin_client.library_title_files.return_value
    listed.files.append(LibraryFile(path=f"{HOST}{FOLDER}\\old\\Dune.mkv", size_bytes=3))
    job = store.create_job(
        release_name=HOME_NAME,
        media_type=MediaType.MOVIE,
        tmdb_id=DUNE,
        replaces=[ReplacedFile.of(old)],
    )
    job = store.update_job(job.id, status=JobStatus.DONE, placed_paths=placed)
    await context.follow_poller.copies.replace_old(job)
    assert not old.exists()
    assert (disk.root / "old" / other).exists()


async def test_a_recording_finished_after_the_home_release_was_started_goes_too(
    movies, follow, disk, torrent_client, watchlist, store, context
):
    await _with_cam(movies, follow, disk, torrent_client, watchlist, store, "Dune.mkv")
    home = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    placed = disk.add("Dune - 1080p.mkv")
    home = store.update_job(home.id, status=JobStatus.DONE, placed_paths=placed)
    copies = context.follow_poller.copies
    home = copies.note_finished(home)
    assert _names(home) == ["Dune.mkv"]
    await copies.replace_old(home)
    assert disk.names() == ["Dune - 1080p.mkv"]


async def _finish_as_the_worker_does(context, notices, store, job, placed) -> str:
    """Runs the last step of the pipeline and returns the message."""
    store.update_job(
        job.id, status=JobStatus.SCAN, placed_paths=placed, dest_path="x", resolved_title="Dune"
    )
    await context.worker._step_scan(store.get_job_by_id(job.id))
    [notice] = notices.hand_out(NoticeDetail.FULL)
    notices.record([NoticeResult(id=notice.id, outcome=NoticeOutcome.SENT, message_id="1")])
    return notice.content


async def test_the_messages_tell_a_cam_from_the_home_release(
    movies, follow, disk, torrent_client, watchlist, store, context, notices, bot_people, mocker
):
    mocker.patch.object(config, "media_notice_detail", NoticeDetail.FULL)
    bot_people.seen("1" * 18, "mick", "Mick")
    bot_people.approve("1" * 18)
    [hello] = notices.hand_out(NoticeDetail.FULL)
    notices.record([NoticeResult(id=hello.id, outcome=NoticeOutcome.SENT, message_id="1")])
    follow(MovieQuality.CAM_FIRST)
    torrent_client.movie_availability.return_value = IN_CINEMAS
    torrent_client.pick_torrent.return_value = _pick(CAM_NAME)
    await movies.check(DUNE)
    cam = store.list_jobs()[0]
    said = await _finish_as_the_worker_does(context, notices, store, cam, disk.add("Dune.mkv"))
    assert said == "Dune is ready to watch in cam quality. The home release replaces it later."
    assert _stage(watchlist, store) is MovieStage.HAS_CAM
    home = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    placed = disk.add("Dune - 1080p.mkv")
    said = await _finish_as_the_worker_does(context, notices, store, home, placed)
    assert said == "Dune is ready to watch as home release, replacing the cam"
    assert watchlist.get(MediaType.MOVIE, DUNE) is None
    assert disk.names() == ["Dune - 1080p.mkv"]


@pytest.mark.parametrize("cam", [True, False], ids=["cam", "home release"])
async def test_copies_that_could_not_be_noted_are_noted_at_the_next_check(
    movies, follow, disk, torrent_client, watchlist, store, context, mocker, cam
):
    """The movie stays on the list until then, or nobody would ever look again."""
    if cam:
        follow(MovieQuality.CAM_FIRST)
        torrent_client.movie_availability.return_value = IN_CINEMAS
        torrent_client.pick_torrent.return_value = _pick(HOME_NAME)
        await movies.check(DUNE)
        job = store.list_jobs()[0]
    else:
        await _with_cam(movies, follow, disk, torrent_client, watchlist, store, "Dune.mkv")
        job = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
        watchlist.set_movie_jobs(DUNE, MovieJobs(job.id, watchlist.movie_jobs(DUNE).cam_job_id))
    placed = disk.add("Dune - 1080p.mkv")
    store.update_job(job.id, status=JobStatus.SCAN, placed_paths=placed, dest_path="x")
    broken = mocker.patch.object(LibraryCopies, "note_finished", side_effect=OSError("no disk"))
    await context.worker._step_scan(store.get_job_by_id(job.id))
    assert store.get_job_by_id(job.id).status is JobStatus.DONE
    assert watchlist.get(MediaType.MOVIE, DUNE) is not None
    mocker.stop(broken)
    await movies.check(DUNE)
    if cam:
        assert store.get_job_by_id(job.id).recording
        assert _stage(watchlist, store) is MovieStage.HAS_CAM
    else:
        assert watchlist.get(MediaType.MOVIE, DUNE) is None
        assert _names(store.get_job_by_id(job.id)) == ["Dune.mkv"]


async def test_a_cam_that_is_gone_already_is_not_replaced(disk, store, context):
    old = Path(disk.add("Dune - CAM.mkv")[0])
    job = store.create_job(
        release_name=HOME_NAME,
        media_type=MediaType.MOVIE,
        tmdb_id=DUNE,
        replaces=[ReplacedFile.of(old)],
    )
    copies = context.follow_poller.copies
    assert copies.arrival(job) is Arrival.REPLACES_CAM
    old.unlink()
    assert copies.arrival(job) is Arrival.PLAIN


async def test_only_a_followed_movie_is_still_watched_for(disk, follow, store, watchlist, context):
    copies = context.follow_poller.copies
    cam = store.create_job(release_name=CAM_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    assert copies.arrival(cam) is Arrival.CAM
    follow()
    assert copies.arrival(cam) is Arrival.CAM_FOR_NOW
    watchlist.set_paused(MediaType.MOVIE, DUNE, True)
    assert copies.arrival(cam) is Arrival.CAM


async def test_replacing_another_good_copy_is_not_about_a_cam(disk, store, context):
    old = ReplacedFile.of(Path(disk.add("Dune - 720p.mkv")[0]))
    job = store.create_job(
        release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE, replaces=[old]
    )
    assert context.follow_poller.copies.arrival(job) is Arrival.PLAIN


async def test_a_recording_never_replaces_another(disk, store, context):
    placed = disk.add("Dune - CAM.mkv")
    old = store.create_job(release_name=CAM_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    store.update_job(old.id, status=JobStatus.DONE, placed_paths=placed)
    new = store.create_job(release_name=CAM_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    new = store.update_job(new.id, status=JobStatus.DONE, placed_paths=disk.add("Dune - 2.mkv"))
    assert context.follow_poller.copies.note_finished(new).replaces == []


async def test_a_recording_jellyfin_does_not_list_yet_is_not_fetched_twice(
    movies, follow, disk, torrent_client, watchlist, store, jellyfin_client
):
    await _with_cam(movies, follow, disk, torrent_client, watchlist, store, "Dune.mkv")
    jellyfin_client.library_titles.return_value = LibraryTitlesResponse(titles=[])
    assert await movies.check(DUNE) == []


@pytest.mark.parametrize(("released", "year"), [("2022-01-02", 2022), ("", None)])
async def test_the_year_is_asked_when_searching(movies, follow, torrent_client, released, year):
    follow()
    torrent_client.tmdb_detail.return_value = _detail(released)
    assert await movies.check(DUNE) == ([HOME_NAME] if year else [])
    if year:
        assert torrent_client.pick_torrent.await_args.kwargs["year"] == year
    else:
        torrent_client.pick_torrent.assert_not_awaited()


async def test_the_stored_year_serves_when_tmdb_is_down(movies, follow, torrent_client):
    follow()
    torrent_client.tmdb_detail.side_effect = _down()
    assert await movies.check(DUNE) == [HOME_NAME]
    assert torrent_client.pick_torrent.await_args.kwargs["year"] == 2021


async def test_a_stop_during_the_search_is_heeded(
    movies, follow, torrent_client, watchlist, mocker
):
    follow()

    def pause(*_args):
        watchlist.set_paused(MediaType.MOVIE, DUNE, True)
        return ("Dune", 2021)

    mocker.patch("medialab_orchestrator.services.download.resolve_title_year", side_effect=pause)
    assert await movies.check(DUNE) == []
    torrent_client.download.assert_not_awaited()
    assert watchlist.movie_jobs(DUNE) == MovieJobs(None, None)


async def test_a_failed_job_without_a_torrent_counts_as_stopped(movies, follow, watchlist, store):
    follow()
    await movies.check(DUNE)
    job = store.list_jobs()[0]
    store.release_hash(job.id)
    store.update_job(job.id, status=JobStatus.FAILED)
    assert _stage(watchlist, store) is MovieStage.STOPPED


async def test_retry_can_take_the_release_that_failed(
    movies, follow, watchlist, store, torrent_client
):
    follow()
    known = "ab" * 20
    torrent_client.pick_torrent.return_value = _pick(HOME_NAME) | {
        "fileUrl": f"magnet:?xt=urn:btih:{known}"
    }
    torrent_client.download.side_effect = None
    torrent_client.download.return_value = {"torrent_hash": known}
    await movies.check(DUNE)
    first = store.list_jobs()[0]
    store.update_job(first.id, status=JobStatus.NEEDS_ATTENTION)
    retry(watchlist, store, DUNE)
    assert await movies.check(DUNE) == [HOME_NAME]
    assert store.get_job_by_id(first.id).status is JobStatus.DISMISSED
    assert store.get_job_by_hash(known).id != first.id


@pytest.mark.parametrize("gone", [True, False])
def test_a_torrent_file_added_again_by_mistake_is_removed(
    app_client, movies, store, torrent_client, gone
):
    known = "ab" * 20
    owner = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    store.stamp_hash(owner.id, known)
    seeding = {"seeding_removed_at": "2026-01-01T00:00:00+00:00"} if gone else {}
    store.update_job(owner.id, status=JobStatus.DONE, **seeding)
    torrent_client.download.side_effect = None
    torrent_client.download.return_value = {"torrent_hash": known}
    body = DOWNLOAD | {"source_url": "https://tracker.example/dune.torrent"}
    assert app_client.post("/api/v1/download", json=body).status_code == 409
    assert torrent_client.remove_transfer.await_count == int(gone)


def test_best_download_before_the_home_release(app_client, movies, torrent_client):
    torrent_client.movie_availability.return_value = IN_CINEMAS
    body = app_client.post("/api/v1/download/best", json=BEST).json()
    assert (body["not_out_yet"], body["job_id"], body["offer"]) == (True, None, None)
    torrent_client.pick_torrent.assert_not_awaited()


def test_best_download_goes_on_when_tmdb_is_down(app_client, movies, torrent_client):
    torrent_client.movie_availability.side_effect = _down()
    assert app_client.post("/api/v1/download/best", json=BEST).json()["job_id"]


def test_best_download_searches_the_number_releases_use(app_client, movies, torrent_client, store):
    number = EpisodeNumber(season=1, episode=27, release_season=2, release_episode=1, absolute=27)
    torrent_client.show_numbering.side_effect = None
    torrent_client.show_numbering.return_value = ShowNumbering(
        tmdb_id=DUNE, group_id="g", episodes=[number]
    )
    body = BEST | {"media_type": "show", "season": 1, "episode": 27}
    assert app_client.post("/api/v1/download/best", json=body).json()["job_id"]
    call = torrent_client.pick_torrent.await_args.kwargs
    assert (call["season"], call["episode"], call["absolute"]) == (2, 1, 27)
    job = store.list_jobs()[0]
    assert (job.season, job.episode) == (1, 27)


def test_an_old_film_with_a_reissue_to_come_is_out():
    old = MovieAvailability(cinema_date=TODAY - timedelta(days=9000), home_date=FUTURE)
    assert is_out_at_home(old, TODAY, FALLBACK_DAYS)


def test_an_unknown_resolution_is_refused(app_client, movies, follow):
    follow()
    body = {"quality": "home", "resolution": "999p"}
    assert app_client.put(f"{BASE}/follow", json=body).status_code == 422


@pytest.mark.parametrize("tag", ["WEB.SCR", "WEBSCREENER", "HDTSRip", "DVDScr", "HDCAM", "DCPRip"])
def test_recordings_are_known_by_name(tag):
    assert is_certainly_cam(f"Dune.2021.{tag}.1080p")


def test_a_tag_that_can_mean_something_else_does_not_delete():
    assert not is_certainly_cam("Dune (2021) TC")


@pytest.mark.parametrize("name", ["Dune.mkv", "Dune - CAM.mkv"])
async def test_a_file_put_in_place_of_the_recording_is_the_users(
    movies, follow, disk, torrent_client, watchlist, store, context, name
):
    await _with_cam(movies, follow, disk, torrent_client, watchlist, store, name)
    (disk.root / name).write_text("my own better copy")
    disk.listed()
    torrent_client.movie_availability.return_value = AT_HOME
    torrent_client.pick_torrent.return_value = _pick(HOME_NAME)
    assert await movies.check(DUNE) == []
    assert watchlist.get(MediaType.MOVIE, DUNE) is None

    home = store.create_job(release_name=HOME_NAME, media_type=MediaType.MOVIE, tmdb_id=DUNE)
    placed = disk.add("Dune - 1080p.mkv")
    home = store.update_job(home.id, status=JobStatus.DONE, placed_paths=placed)
    assert context.follow_poller.copies.note_finished(home).replaces == []


def test_a_copy_that_cannot_be_replaced_says_so(app_client, disk, store, jellyfin_client):
    (disk.root / "BDMV").mkdir()
    files = jellyfin_client.library_title_files
    disk.listed()
    files.return_value.files.append(LibraryFile(path=f"{HOST}{FOLDER}\\BDMV", size_bytes=3))
    response = app_client.post("/api/v1/download", json=DOWNLOAD | {"existing": "replace"})
    assert (response.status_code, response.json()["code"]) == (409, "COPY_NOT_REPLACEABLE")
    assert store.list_jobs() == []


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_a_changed_follow_still_says_what_is_in_the_library(
    app_client, follow, jellyfin_client, action
):
    follow()
    jellyfin_client.library_tmdb_ids.return_value = LibraryTmdbIdsResponse(
        media_type=MediaType.MOVIE, tmdb_ids=[DUNE]
    )
    assert app_client.post(f"{BASE}/follow/{action}").json()["in_library"] is True


async def test_a_movie_nobody_shared_is_left_out_the_next_time(
    movies, follow, store, torrent_client
):
    follow()
    await movies.check(DUNE)
    [job] = store.list_jobs()
    assert job.picked_name == HOME_NAME
    store.update_job(job.id, status=JobStatus.DISMISSED, verdict=Verdict.DEAD)
    movies.wake()
    retry(movies._watchlist, store, DUNE)
    await movies.check(DUNE)
    assert HOME_NAME in torrent_client.pick_torrent.await_args.kwargs["exclude"]

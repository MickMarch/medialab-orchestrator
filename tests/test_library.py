"""Deleting library titles: what the plan picks, what it refuses, what follows."""

import json
from pathlib import Path

import pytest
from medialab_contracts import (
    FollowRequest,
    FollowStart,
    FollowStartMode,
    LibraryDeleteRequest,
    LibraryFile,
    LibraryFilesResponse,
    LibrarySelection,
    LibraryTitle,
    LibraryTitlesResponse,
    MediaType,
    SubmissionState,
    WatchlistAddRequest,
    WatchlistKind,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import library as library_module
from medialab_orchestrator.services.library import (
    NOT_IN_MEDIA_FOLDER,
    NOTHING_SELECTED,
    PLAN_CHANGED,
    SIZE_DIFFERS,
    LibraryService,
)
from medialab_orchestrator.store import JobStatus

HOST = "F:\\Media\\"
TMDB_ID = 7


class Library:
    """A media folder on disk and the Jellyfin that describes it."""

    def __init__(self, root: Path, jellyfin) -> None:
        self.root = root
        self.titles: dict[str, LibraryTitle] = {}
        self.files: dict[str, list[LibraryFile]] = {}
        jellyfin.library_titles.side_effect = self._list
        jellyfin.library_title_files.side_effect = self._files

    async def _list(self) -> LibraryTitlesResponse:
        return LibraryTitlesResponse(titles=list(self.titles.values()))

    async def _files(self, item_id: str) -> LibraryFilesResponse:
        return LibraryFilesResponse(title=self.titles[item_id], files=self.files[item_id])

    def write(self, *paths: str) -> None:
        for path in paths:
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(path)

    def _add(self, media_type: MediaType, name: str, path: str, files: list[LibraryFile]) -> str:
        item_id = f"{len(self.titles) + 1:032x}"
        self.titles[item_id] = LibraryTitle(
            item_id=item_id, media_type=media_type, title=name, tmdb_id=TMDB_ID, path=path
        )
        self.files[item_id] = files
        return item_id

    def _file(self, path: str, **fields) -> LibraryFile:
        self.write(path)
        return LibraryFile(path=HOST + path.replace("/", "\\"), size_bytes=len(path), **fields)

    def movie(self, path: str) -> str:
        file = self._file(f"Movies/{path}")
        return self._add(MediaType.MOVIE, path, file.path, [file])

    def show(self, folder: str, *episodes: tuple[str, int, int]) -> str:
        files = [
            self._file(f"Shows/{folder}/{path}", season=season, episode=number)
            for path, season, number in episodes
        ]
        return self._add(MediaType.SHOW, folder, f"{HOST}Shows\\{folder}", files)

    def left(self) -> list[str]:
        return sorted(
            p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()
        )


@pytest.fixture
def library(tmp_path, jellyfin_client, mocker) -> Library:
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    return Library(tmp_path, jellyfin_client)


@pytest.fixture
def service(store, watchlist, torrent_client, jellyfin_client) -> LibraryService:
    return LibraryService(
        store=store,
        watchlist=watchlist,
        torrent_client=torrent_client,
        jellyfin_client=jellyfin_client,
    )


async def _delete(service: LibraryService, item_id: str, *, stop=False, **scope):
    selection = LibrarySelection(item_id=item_id, **scope)
    plan = await service.plan(selection)
    return await service.delete(
        LibraryDeleteRequest(
            **selection.model_dump(), fingerprint=plan.fingerprint, stop_following=stop
        )
    )


# --- what goes ---


async def test_a_movie_goes_with_its_folder(library, service, jellyfin_client):
    movie = library.movie("Dune (2021)/Dune.mkv")
    library.write("Movies/Dune (2021)/Subs/en.srt")
    library.movie("Other/Other.mkv")
    plan = await service.plan(LibrarySelection(item_id=movie))
    assert plan.files == ["Dune (2021)/Dune.mkv", "Dune (2021)/Subs/en.srt"]
    result = await _delete(service, movie)
    assert library.left() == ["Movies/Other/Other.mkv"]
    assert not (library.root / "Movies/Dune (2021)").exists()
    assert (result.files_removed, result.bytes_freed) == (2, plan.size_bytes)
    jellyfin_client.scan.assert_awaited_once_with(
        path=HOST + "Movies\\Dune (2021)\\Dune.mkv", update_type="Deleted"
    )


async def test_a_loose_movie_goes_with_the_files_of_its_name_only(library, service):
    movie = library.movie("Alien.mkv")
    library.movie("Alien.Romulus.mkv")
    library.write(
        "Movies/Alien.en.srt",
        "Movies/Alien-poster.jpg",
        "Movies/Alien.trickplay/320/0.jpg",
        "Movies/Alien.trickplay/320/1.jpg",
        "Movies/Alien.Romulus.srt",
        "Movies/Aliens.srt",
    )
    plan = await service.plan(LibrarySelection(item_id=movie))
    assert plan.files == ["Alien-poster.jpg", "Alien.en.srt", "Alien.mkv", "Alien.trickplay"]
    await _delete(service, movie)
    assert library.left() == [
        "Movies/Alien.Romulus.mkv",
        "Movies/Alien.Romulus.srt",
        "Movies/Aliens.srt",
    ]


async def test_a_folder_shared_by_two_movies_stays(library, service):
    first = library.movie("Trilogy/One.mkv")
    library.movie("Trilogy/Two.mkv")
    await _delete(service, first)
    assert library.left() == ["Movies/Trilogy/Two.mkv"]


async def test_an_episode_and_its_companions(library, service):
    show = library.show("Show", ("Season 01/S01E01.mkv", 1, 1), ("Season 01/S01E02.mkv", 1, 2))
    library.write("Shows/Show/Season 01/S01E01.srt", "Shows/Show/Season 01/S01E02.srt")
    await _delete(service, show, season=1, episode=1)
    assert library.left() == ["Shows/Show/Season 01/S01E02.mkv", "Shows/Show/Season 01/S01E02.srt"]


async def test_a_season_goes_with_its_folder(library, service):
    show = library.show("Show", ("Season 01/S01E01.mkv", 1, 1), ("Season 02/S02E01.mkv", 2, 1))
    library.write("Shows/Show/Season 01/season.nfo")
    await _delete(service, show, season=1)
    assert library.left() == ["Shows/Show/Season 02/S02E01.mkv"]


async def test_a_video_jellyfin_has_not_seen_keeps_the_season_folder(library, service):
    show = library.show("Show", ("Season 01/S01E01.mkv", 1, 1), ("Season 02/S02E01.mkv", 2, 1))
    library.write("Shows/Show/Season 01/S01E09.mkv")
    await _delete(service, show, season=1)
    assert "Shows/Show/Season 01/S01E09.mkv" in library.left()


async def test_a_whole_show(library, service):
    show = library.show("Show", ("Season 01/S01E01.mkv", 1, 1), ("Season 02/S02E01.mkv", 2, 1))
    await _delete(service, show)
    assert library.left() == []
    assert (library.root / "Shows").exists()


async def test_a_file_already_gone_is_skipped(library, service):
    show = library.show("Show", ("S01E01.mkv", 1, 1), ("S01E02.mkv", 1, 2), ("S02E01.mkv", 2, 1))
    (library.root / "Shows/Show/S01E01.mkv").unlink()
    await _delete(service, show, season=1)
    assert library.left() == ["Shows/Show/S02E01.mkv"]


async def test_a_show_left_with_metadata_only_can_be_cleared(library, service):
    show = library.show("Show")
    library.write("Shows/Show/tvshow.nfo", "Shows/Show/Season 01/S01E01.nfo")
    await _delete(service, show)
    assert library.left() == []


async def test_a_show_without_episodes_keeps_videos_jellyfin_has_not_seen(library, service):
    show = library.show("Show")
    library.write("Shows/Show/S01E01.mkv")
    assert (await service.plan(LibrarySelection(item_id=show))).refused == NOTHING_SELECTED


# --- what is refused ---


@pytest.mark.parametrize(
    "path",
    [
        "D:\\Elsewhere\\Dune.mkv",
        "F:\\Media\\Movies",
        "F:\\Media\\Movies\\",
        "F:\\Media\\Movies\\..\\Shows\\Show\\S01E01.mkv",
    ],
)
async def test_a_path_outside_or_the_root_itself_is_refused(library, service, path):
    movie = library.movie("Dune/Dune.mkv")
    library.show("Show", ("S01E01.mkv", 1, 1))
    library.files[movie] = [LibraryFile(path=path)]
    before = library.left()
    assert (await service.plan(LibrarySelection(item_id=movie))).refused == NOT_IN_MEDIA_FOLDER
    with pytest.raises(AppException) as raised:
        await _delete(service, movie)
    assert raised.value.status_code == 409
    assert library.left() == before


async def test_a_file_that_is_not_the_one_jellyfin_shows_is_refused(library, service):
    movie = library.movie("Dune/Dune.mkv")
    (library.root / "Movies/Dune/Dune.mkv").write_text("a different film")
    assert (await service.plan(LibrarySelection(item_id=movie))).refused == SIZE_DIFFERS


async def test_a_season_the_show_does_not_have(library, service):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    assert (
        await service.plan(LibrarySelection(item_id=show, season=4))
    ).refused == NOTHING_SELECTED


async def test_files_that_changed_after_the_plan_are_not_deleted(library, service):
    movie = library.movie("Dune/Dune.mkv")
    plan = await service.plan(LibrarySelection(item_id=movie))
    library.write("Movies/Dune/new.txt")
    with pytest.raises(AppException) as raised:
        await service.delete(LibraryDeleteRequest(item_id=movie, fingerprint=plan.fingerprint))
    assert raised.value.detail == PLAN_CHANGED
    assert len(library.left()) == 2


async def test_a_file_in_use_says_so(library, service, mocker):
    movie = library.movie("Dune/Dune.mkv")
    mocker.patch.object(library_module, "remove_path", side_effect=PermissionError)
    with pytest.raises(AppException) as raised:
        await _delete(service, movie)
    assert "may be playing" in raised.value.detail


# --- jobs ---


def _placed(store, library, *paths, torrent_hash="a" * 40, **fields):
    job = store.create_job(
        torrent_hash=torrent_hash, release_name="x", media_type=MediaType.SHOW, tmdb_id=TMDB_ID
    )
    return store.update_job(
        job.id,
        status=JobStatus.DONE,
        placed_paths=json.dumps([str(library.root / p) for p in paths]),
        **fields,
    )


async def test_a_job_whose_files_all_go_is_deleted_with_its_torrent(
    library, service, store, torrent_client
):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    job = _placed(store, library, "Shows/Show/S01E01.mkv")
    assert (await service.plan(LibrarySelection(item_id=show))).torrent
    await _delete(service, show)
    assert store.get_job_by_id(job.id).status is JobStatus.DELETED
    torrent_client.remove_transfer.assert_awaited_once_with("a" * 40, delete_files=True)


async def test_a_season_pack_keeps_its_job_for_the_other_episodes(
    library, service, store, torrent_client
):
    show = library.show("Show", ("S01E01.mkv", 1, 1), ("S01E02.mkv", 1, 2))
    job = _placed(store, library, "Shows/Show/S01E01.mkv", "Shows/Show/S01E02.mkv")
    await _delete(service, show, season=1, episode=1)
    kept = store.get_job_by_id(job.id)
    assert kept.status is JobStatus.DONE
    assert [Path(p).name for p in kept.placed_paths] == ["S01E02.mkv"]
    torrent_client.remove_transfer.assert_not_awaited()


# --- Auto-download ---


@pytest.fixture
def followed(watchlist):
    watchlist.add(MediaType.SHOW, TMDB_ID, WatchlistAddRequest(title="Show"))
    watchlist.follow(TMDB_ID, FollowRequest(start=FollowStart(mode=FollowStartMode.BEGINNING)))


async def test_a_deleted_episode_is_not_fetched_again(library, service, watchlist, followed):
    show = library.show("Show", ("S01E01.mkv", 1, 1), ("S01E02.mkv", 1, 2))
    assert (await service.plan(LibrarySelection(item_id=show))).following
    await _delete(service, show, season=1, episode=1)
    assert watchlist.submissions(TMDB_ID) == {(1, 1): (SubmissionState.IGNORED, None)}


async def test_every_episode_of_one_file_is_kept_from_returning(
    library, service, watchlist, followed
):
    show = library.show("Show", ("S01E01-E02.mkv", 1, 1), ("S01E03.mkv", 1, 3))
    library.files[show][0].episode_end = 2
    await _delete(service, show, season=1, episode=2)
    assert set(watchlist.submissions(TMDB_ID)) == {(1, 1), (1, 2)}


async def test_deleting_a_show_can_stop_auto_download(library, service, watchlist, followed):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    await _delete(service, show, stop=True)
    assert watchlist.get(MediaType.SHOW, TMDB_ID).kind is WatchlistKind.SAVED


async def test_a_show_that_is_not_followed_leaves_no_trace(library, service, watchlist):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    await _delete(service, show)
    assert watchlist.submissions(TMDB_ID) == {}


async def test_jellyfin_being_down_afterwards_is_not_a_failure(library, service, jellyfin_client):
    movie = library.movie("Dune/Dune.mkv")
    jellyfin_client.scan.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    assert (await _delete(service, movie)).files_removed == 1


# --- routes ---


def test_routes(app_client, unauthed_client, library, jellyfin_client):
    movie = library.movie("Dune/Dune.mkv")
    assert app_client.get("/api/v1/library").json()["titles"][0]["item_id"] == movie
    jellyfin_client.library_poster.return_value = (b"img", "image/webp")
    assert app_client.get(f"/api/v1/library/{movie}/poster").content == b"img"
    assert app_client.get("/api/v1/library/System/poster").status_code == 422
    files = app_client.get(f"/api/v1/library/{movie}/files").json()["files"]
    assert files[0]["path"].endswith("Dune.mkv")
    plan = app_client.post("/api/v1/library/deletion-plan", json={"item_id": movie}).json()
    body = {"item_id": movie, "fingerprint": plan["fingerprint"]}
    assert app_client.post("/api/v1/library/delete", json=body).json()["files_removed"] == 1


@pytest.mark.parametrize("path", ["deletion-plan", "delete"])
def test_routes_need_the_key(unauthed_client, path):
    assert unauthed_client.post(f"/api/v1/library/{path}", json={}).status_code == 403

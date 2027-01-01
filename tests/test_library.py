"""Deleting library titles: what the plan picks, what it refuses, what follows."""

import json
from pathlib import Path

import pytest
from medialab_contracts import (
    LIBRARY_PLANS_MAX,
    FollowRequest,
    FollowStart,
    FollowStartMode,
    LibraryDeleteRequest,
    LibraryFile,
    LibraryFilesResponse,
    LibraryListingResponse,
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
    CONTAINS_ANOTHER,
    HOST_FOLDER_UNKNOWN,
    LINK_LEADS_OUTSIDE,
    NOT_IN_MEDIA_FOLDER,
    NOTHING_SELECTED,
    PLAN_CHANGED,
    SIZE_DIFFERS,
    LibraryService,
    titles_still_there,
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
        jellyfin.library_files_of_all.side_effect = self._everything

    async def _everything(self) -> LibraryListingResponse:
        return LibraryListingResponse(titles=[await self._files(i) for i in self.titles])

    async def _list(self, *, details: bool = False) -> LibraryTitlesResponse:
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
    mocker.patch.object(config, "media_host_dir", "F:/Media")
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


async def test_names_that_start_the_same_are_other_titles(library, service):
    movie = library.movie("Alien.mkv")
    library.movie("Alien.Resurrection.1997/r.mkv")
    library.movie("Alien-Covenant/c.mkv")
    library.movie("Alien.Special.wmv")
    library.write("Movies/Alien.Unseen.1999/u.mkv", "Movies/Alien.backup.zip")
    before = library.left()
    await _delete(service, movie)
    assert library.left() == [path for path in before if path != "Movies/Alien.mkv"]


async def test_another_version_of_a_neighbour_keeps_its_folder(library, service):
    movie = library.movie("Shared/Alien.mkv")
    heat = library.movie("Heat/Heat.mkv")
    library.write("Movies/Shared/Heat-4k.mkv")
    library.titles[heat].paths = [
        library.titles[heat].path,
        HOST + "Movies\\Shared\\Heat-4k.mkv",
    ]
    await _delete(service, movie)
    assert library.left() == ["Movies/Heat/Heat.mkv", "Movies/Shared/Heat-4k.mkv"]


async def test_a_neighbour_spelled_or_placed_differently_keeps_its_folder(library, service):
    movie = library.movie("Shared/A.mkv")
    other = library.movie("Shared/B.mkv")
    library.titles[other].path = HOST + "movies\\SHARED\\renamed since.mkv"
    await _delete(service, movie)
    assert library.left() == ["Movies/Shared/B.mkv"]


async def test_an_old_format_jellyfin_has_not_seen_keeps_the_season_folder(library, service):
    show = library.show("Show", ("Season 01/S01E01.mkv", 1, 1), ("Season 02/S02E01.mkv", 2, 1))
    library.write("Shows/Show/Season 01/S01E09.wmv")
    await _delete(service, show, season=1)
    assert "Shows/Show/Season 01/S01E09.wmv" in library.left()


async def test_an_episode_then_the_show_leaves_nothing(library, service):
    show = library.show("Show", ("S01/E01.mkv", 1, 1), ("S01/E02.mkv", 1, 2))
    library.write("Shows/Show/tvshow.nfo", "Shows/Show/S01/season.nfo")
    await _delete(service, show, season=1, episode=1)
    await _delete(service, show)
    assert library.left() == []


async def test_a_title_that_cannot_be_placed_makes_unknown_videos_count(library, service):
    movie = library.movie("Shared/A.mkv")
    other = library.movie("Shared/B.mkv")
    library.titles[other].path = "\\\\PC\\share\\Movies\\Shared\\B.mkv"
    await _delete(service, movie)
    assert library.left() == ["Movies/Shared/B.mkv"]


async def test_one_version_of_a_movie_goes_and_the_other_stays(library, service, store):
    movie = library.movie("Dune (2021)/Dune (2021) - 2160p.mkv")
    other = library._file("Movies/Dune (2021)/Dune (2021) - 1080p.mkv")
    library.files[movie].append(other)
    library.titles[movie].paths = [f.path for f in library.files[movie]]
    library.write(
        "Movies/Dune (2021)/poster.jpg",
        "Movies/Dune (2021)/Dune (2021) - 1080p.srt",
        "Movies/Dune (2021)/Dune (2021) - 2160p.srt",
    )
    await _delete(service, movie, path=other.path)
    assert library.left() == [
        "Movies/Dune (2021)/Dune (2021) - 2160p.mkv",
        "Movies/Dune (2021)/Dune (2021) - 2160p.srt",
        "Movies/Dune (2021)/poster.jpg",
    ]
    assert [f.path for f in (await service.files(movie)).files] == [library.titles[movie].path]


async def test_an_episode_with_a_version_left_is_not_marked_deleted(
    library, service, watchlist, followed
):
    show = library.show("Show", ("S01E01 - 1080p.mkv", 1, 1), ("S01E01 - 720p.mkv", 1, 1))
    await _delete(service, show, path=library.files[show][1].path)
    assert library.left() == ["Shows/Show/S01E01 - 1080p.mkv"]
    assert watchlist.submissions(TMDB_ID) == {}


async def test_the_last_version_of_an_episode_marks_it_deleted(
    library, service, store, watchlist, followed
):
    show = library.show("Show", ("S01E01 - 1080p.mkv", 1, 1), ("S01E01 - 720p.mkv", 1, 1))
    library.write("Shows/Show/tvshow.nfo")
    job = _placed(store, library, "Shows/Show/S01E01 - 1080p.mkv")
    watchlist.record_submission(TMDB_ID, 1, 1, job_id=job.id)
    first, second = (file.path for file in library.files[show])
    await _delete(service, show, path=first)
    assert watchlist.submissions(TMDB_ID)[(1, 1)][0] is not SubmissionState.IGNORED
    await _delete(service, show, path=second)
    assert watchlist.submissions(TMDB_ID)[(1, 1)][0] is SubmissionState.IGNORED
    assert library.left() == []


async def test_versions_of_one_name_share_their_companions(library, service):
    movie = library.movie("Dune/Dune.mkv")
    other = library._file("Movies/Dune/Dune.mp4")
    library.files[movie].append(other)
    library.titles[movie].paths = [f.path for f in library.files[movie]]
    library.write("Movies/Dune/Dune.en.srt", "Movies/Dune/Dune.nfo")
    await _delete(service, movie, path=other.path)
    assert library.left() == [
        "Movies/Dune/Dune.en.srt",
        "Movies/Dune/Dune.mkv",
        "Movies/Dune/Dune.nfo",
    ]


async def test_a_companion_spelled_in_another_case_stays_with_its_video(library, service):
    movie = library.movie("Dune.mkv")
    library.movie("Dune-1080p.mkv")
    library.write("Movies/Dune-1080P.en.srt", "Movies/dune.en.srt")
    await _delete(service, movie)
    assert library.left() == ["Movies/Dune-1080P.en.srt", "Movies/Dune-1080p.mkv"]


async def test_a_path_that_is_not_one_of_the_title_is_refused(library, service):
    movie = library.movie("Dune/Dune.mkv")
    other = library.movie("Other/Other.mkv")
    selection = LibrarySelection(item_id=movie, path=library.titles[other].path)
    assert (await service.plan(selection)).refused == NOTHING_SELECTED


# --- what is refused ---


async def test_a_disc_folder_with_another_title_inside_is_refused(library, service):
    disc = library.movie("Disc/BDMV/index.bdmv")
    library.movie("Disc/Other.mkv")
    folder = HOST + "Movies\\Disc"
    library.titles[disc].path = folder
    library.files[disc] = [LibraryFile(path=folder)]
    assert (await service.plan(LibrarySelection(item_id=disc))).refused == CONTAINS_ANOTHER


@pytest.mark.parametrize(
    "path",
    [
        "D:\\Elsewhere\\Dune.mkv",
        "E:\\Backup\\Movies\\Dune\\Dune.mkv",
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


async def test_a_file_two_titles_use_is_refused(library, service):
    movie = library.movie("Dune/Dune.mkv")
    other = library.movie("Other/Other.mkv")
    library.titles[other].path = library.titles[movie].path
    plan = await service.plan(LibrarySelection(item_id=movie))
    assert plan.refused is not None and "Other/Other.mkv" in plan.refused


async def test_without_the_host_folder_nothing_is_deleted(library, service, mocker):
    movie = library.movie("Dune/Dune.mkv")
    mocker.patch.object(config, "media_host_dir", None)
    assert (await service.plan(LibrarySelection(item_id=movie))).refused == HOST_FOLDER_UNKNOWN


async def test_a_link_is_refused_before_anything_changes(library, service, mocker):
    movie = library.movie("Dune/Dune.mkv")
    mocker.patch.object(library_module, "leads_outside", return_value=True)
    assert (await service.plan(LibrarySelection(item_id=movie))).refused == LINK_LEADS_OUTSIDE


def test_a_link_out_of_the_media_folder_is_recognised(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "elsewhere").mkdir()
    try:
        (tmp_path / "root/link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("this account may not create links")
    assert library_module.leads_outside(tmp_path / "root/link", tmp_path / "root")
    assert not library_module.leads_outside(tmp_path / "root/plain", tmp_path / "root")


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


async def test_a_delete_that_fails_halfway_can_be_finished(
    library, service, store, jellyfin_client, mocker
):
    show = library.show("Show", ("S01E01.mkv", 1, 1), ("S01E02.mkv", 1, 2), ("S02E01.mkv", 2, 1))
    job = _placed(store, library, "Shows/Show/S01E01.mkv", "Shows/Show/S01E02.mkv")
    remove = library_module.remove_path

    def locked(path, root):
        if path.name == "S01E02.mkv":
            raise PermissionError
        remove(path, root)

    mocker.patch.object(library_module, "remove_path", side_effect=locked)
    with pytest.raises(AppException) as raised:
        await _delete(service, show, season=1)
    assert "S01E02.mkv" in raised.value.detail
    assert [Path(p).name for p in store.get_job_by_id(job.id).placed_paths] == ["S01E02.mkv"]
    jellyfin_client.scan.assert_awaited_once()
    mocker.patch.object(library_module, "remove_path", side_effect=remove)
    await _delete(service, show, season=1)
    assert store.get_job_by_id(job.id).status is JobStatus.DELETED
    assert library.left() == ["Shows/Show/S02E01.mkv"]


async def test_the_video_goes_last(library, service, mocker):
    movie = library.movie("Dune/a.mkv")
    library.write("Movies/Dune/z.srt", "Movies/Dune/extras/x.mkv")
    gone = []
    unlink = Path.unlink
    mocker.patch.object(
        Path, "unlink", autospec=True, side_effect=lambda p, *a: (gone.append(p.name), unlink(p))
    )
    await _delete(service, movie)
    assert gone == ["z.srt", "x.mkv", "a.mkv"]


async def test_what_was_deleted_is_not_listed_while_jellyfin_catches_up(library, service):
    show = library.show("Show", ("S01E01.mkv", 1, 1), ("S01E02.mkv", 1, 2))
    movie = library.movie("Dune/Dune.mkv")
    other = library.movie("Other/Other.mkv")
    await _delete(service, show, season=1, episode=1)
    await _delete(service, movie)
    left = await service.files(show)
    assert [f.episode for f in left.files] == [2] and left.title.episode_count == 1
    assert [t.item_id for t in await titles_still_there(list(library.titles.values()))] == [
        show,
        other,
    ]


async def test_a_drive_that_is_away_hides_and_deletes_nothing(library, service, store, mocker):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    movie = library.movie("Dune/Dune.mkv")
    job = _placed(store, library, "Shows/Show/S01E01.mkv")
    shows = library.root / "Shows"
    mocker.patch.object(
        library_module, "remove_path", side_effect=lambda *_: shows.rename(library.root / "away")
    )
    mocker.patch.object(library_module, "prune_empty_parents")
    await _delete(service, show)
    assert store.get_job_by_id(job.id).status is JobStatus.DONE
    (library.root / "Movies").rename(library.root / "gone")
    (library.root / "Movies").mkdir()
    assert {t.item_id for t in await titles_still_there(list(library.titles.values()))} == {
        show,
        movie,
    }


async def test_a_name_spelled_in_another_case_is_found(library, service):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    library.files[show][0].path = HOST + "SHOWS\\show\\s01e01.MKV"
    files = (await service.plan(LibrarySelection(item_id=show))).files
    assert [name.casefold() for name in files] == ["show/s01e01.mkv"]


async def test_a_title_outside_the_media_folder_is_still_listed(library, service):
    movie = library.movie("Dune/Dune.mkv")
    library.titles[movie].path = "E:\\Films\\Dune.mkv"
    assert len(await titles_still_there(list(library.titles.values()))) == 1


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


async def test_one_file_listed_once_per_episode_keeps_both_from_returning(
    library, service, watchlist, followed
):
    show = library.show("Show", ("S01E01-E02.mkv", 1, 1), ("S01E03.mkv", 1, 3))
    library.files[show].append(library.files[show][0].model_copy(update={"episode": 2}))
    await _delete(service, show, season=1, episode=1)
    assert set(watchlist.submissions(TMDB_ID)) == {(1, 1), (1, 2)}
    assert library.left() == ["Shows/Show/S01E03.mkv"]


async def test_a_delete_that_does_not_happen_keeps_the_follow(
    library, service, store, watchlist, followed, torrent_client
):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    _placed(store, library, "Shows/Show/S01E01.mkv")
    torrent_client.remove_transfer.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="down"
    )
    with pytest.raises(AppException):
        await _delete(service, show, stop=True)
    assert watchlist.get(MediaType.SHOW, TMDB_ID).kind is WatchlistKind.FOLLOWING
    assert library.left() == ["Shows/Show/S01E01.mkv"]


async def test_deleting_a_show_can_stop_auto_download(library, service, watchlist, followed):
    show = library.show("Show", ("S01E01.mkv", 1, 1))
    await _delete(service, show, stop=True)
    assert watchlist.get(MediaType.SHOW, TMDB_ID) is None
    assert watchlist.submissions(TMDB_ID) == {}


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


# --- several titles ---


async def test_several_titles_get_the_plans_they_would_get_alone(library, service, jellyfin_client):
    movie = library.movie("Dune/Dune.mkv")
    show = library.show("Show", ("S01E01.mkv", 1, 1), ("S01E02.mkv", 1, 2))
    library.movie("Other/Other.mkv")
    alone = [await service.plan(LibrarySelection(item_id=i)) for i in (show, movie)]
    jellyfin_client.library_title_files.reset_mock()
    assert await service.plans([show, movie, show, "f" * 32]) == alone
    jellyfin_client.library_files_of_all.assert_awaited_once_with()
    jellyfin_client.library_title_files.assert_not_awaited()
    assert len(library.left()) == 4


async def test_one_refused_title_does_not_hold_up_the_others(library, service):
    movie = library.movie("Dune/Dune.mkv")
    shared = library.movie("Shared/Shared.mkv")
    again = library.movie("Again/Again.mkv")
    library.titles[again].path = library.titles[shared].path
    plans = await service.plans([shared, movie])
    assert [bool(plan.refused) for plan in plans] == [True, False]


async def test_a_title_that_cannot_be_read_does_not_hold_up_the_others(library, service, mocker):
    bad, good = library.movie("Bad/Bad.mkv"), library.movie("Dune/Dune.mkv")
    real = service._resolve

    def resolve(selection, *args):
        if selection.item_id == bad:
            raise PermissionError("locked")
        return real(selection, *args)

    mocker.patch.object(service, "_resolve", side_effect=resolve)
    plans = await service.plans([bad, good])
    assert [(bool(p.refused), bool(p.fingerprint)) for p in plans] == [(True, False), (False, True)]


def test_plans_route(app_client, library):
    movie = library.movie("Dune/Dune.mkv")
    url = "/api/v1/library/deletion-plans"
    [plan] = app_client.post(url, json={"item_ids": [movie]}).json()["plans"]
    alone = app_client.post("/api/v1/library/deletion-plan", json={"item_id": movie}).json()
    assert plan == alone
    too_many = [f"{n:032x}" for n in range(LIBRARY_PLANS_MAX + 1)]
    for item_ids in ([], ["../x"], too_many):
        assert app_client.post(url, json={"item_ids": item_ids}).status_code == 422


@pytest.mark.parametrize(("query", "genres"), [("", []), ("?details=true", ["Drama"])])
def test_the_list_has_details_only_when_told_to(library, request, query, genres):
    library.titles[library.movie("Dune/Dune.mkv")].genres = ["Drama"]
    app_client = request.getfixturevalue("app_client")
    [title] = app_client.get(f"/api/v1/library{query}").json()["titles"]
    assert title["genres"] == genres


# --- routes ---


def test_routes(library, jellyfin_client, request):
    movie = library.movie("Dune/Dune.mkv")
    other = library.movie("Heat/Heat.mkv")
    jellyfin_client.scan.side_effect = lambda **_: jellyfin_client.on_scan(is_deletion=True)
    # The list is read when the gateway starts.
    app_client = request.getfixturevalue("app_client")
    assert app_client.get("/api/v1/library").json()["titles"][0]["item_id"] == movie
    jellyfin_client.library_poster.return_value = (b"img", "image/webp")
    assert app_client.get(f"/api/v1/library/{movie}/poster").content == b"img"
    assert app_client.get("/api/v1/library/System/poster").status_code == 422
    files = app_client.get(f"/api/v1/library/{movie}/files").json()["files"]
    assert files[0]["path"].endswith("Dune.mkv")
    plan = app_client.post("/api/v1/library/deletion-plan", json={"item_id": movie}).json()
    body = {"item_id": movie, "fingerprint": plan["fingerprint"]}
    assert app_client.post("/api/v1/library/delete", json=body).json()["files_removed"] == 1
    left = app_client.get("/api/v1/library").json()["titles"]
    assert [title["item_id"] for title in left] == [other]


@pytest.mark.parametrize("path", ["deletion-plan", "deletion-plans", "delete"])
def test_routes_need_the_key(unauthed_client, path):
    assert unauthed_client.post(f"/api/v1/library/{path}", json={}).status_code == 403


async def test_what_decides_about_files_never_uses_the_kept_list(
    context, library, service, jellyfin_client
):
    movie = library.movie("Dune/Dune.mkv")
    assert len((await context.library_list.titles()).titles) == 1
    library.titles[movie] = library.titles[movie].model_copy(update={"title": "Now"})
    assert (await service.plan(LibrarySelection(item_id=movie))).title == "Now"
    assert [title.title for title in await service.titles_now()] == ["Now"]

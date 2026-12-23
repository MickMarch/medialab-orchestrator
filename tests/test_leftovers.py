"""Leftovers: what is listed and suggested, what never is, and removing it."""

import json
import os
import time
from pathlib import Path

import pytest
from medialab_contracts import (
    LeftoverKind,
    LeftoversRemoveRequest,
    MediaType,
    TidyState,
)

from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import deletion
from medialab_orchestrator.services import leftovers as module
from medialab_orchestrator.services.leftovers import LeftoversService
from medialab_orchestrator.store import JobStatus

HASH = "a" * 40
LONG_AGO = time.time() - 10 * module.RECENT_SECONDS
MOVIE = "Movies/Dune (2021)/Dune (2021).mkv"
STAGED = "_incoming/Movies/Dune.2021.1080p-GRP"


class Media:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, path: str, size: int = 10, *, recent: bool = False) -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"x" * size)
        if not recent:
            self.age()
        return file

    def age(self) -> None:
        for path in [*self.root.rglob("*")]:
            os.utime(path, (LONG_AGO, LONG_AGO))

    def left(self) -> set[str]:
        return {p.relative_to(self.root).as_posix() for p in self.root.rglob("*")}


@pytest.fixture
def media(tmp_path, mocker) -> Media:
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    media = Media(tmp_path)
    media.write(MOVIE, 1000)
    return media


@pytest.fixture
def transfers(torrent_client) -> list[dict]:
    listed: list[dict] = []
    torrent_client.transfers.return_value = {"data": listed}
    return listed


@pytest.fixture
def service(context, media, transfers) -> LeftoversService:
    return LeftoversService(
        jobs=context.store,
        torrent_client=context.torrent,
        jellyfin_client=context.jellyfin,
        tidy=context.tidy,
    )


def _torrent(state="stoppedUP", content="/elsewhere/x", torrent_hash=HASH) -> dict:
    return {"hash": torrent_hash, "name": "Heat", "state": state, "content_path": str(content)}


def _job(store, status, torrent_hash=HASH, updated_at="2026-01-01T00:00:00+00:00", **fields):
    job = store.create_job(
        torrent_hash=torrent_hash,
        release_name="Dune.2021.1080p-GRP",
        media_type=MediaType.MOVIE,
        tmdb_id=1,
    )
    job = store.update_job(job.id, status=status, **fields)
    with store._cursor() as cur:
        cur.execute("UPDATE pipeline_job SET updated_at = ? WHERE id = ?", (updated_at, job.id))
    return job


async def _listed(service) -> list[tuple]:
    found = (await service.look()).leftovers
    return [(item.kind, item.name, item.reason, item.suggested) for item in found]


async def _remove(service, *kinds):
    found = (await service.look()).leftovers
    chosen = [item.fingerprint for item in found if not kinds or item.kind in kinds]
    return await service.remove(LeftoversRemoveRequest(fingerprints=chosen))


async def test_a_clean_library_has_none(service, media):
    media.write("Movies/Dune (2021)/movie.nfo")
    media.write("Movies/Dune (2021)/folder.jpg")
    media.write("Movies/Dune (2021)/Dune (2021).txt")
    assert await _listed(service) == []


@pytest.mark.parametrize(
    ("names", "reason", "suggested"),
    [
        (["movie.nfo", "folder.jpg", "Old.eng.srt", "Old.trickplay/320/0.jpg"], "NO_VIDEO", True),
        (["RARBG.txt", "setup.exe"], "NO_VIDEO", True),
        (["movie.nfo", "Old.rar"], "NO_VIDEO_OTHER_FILES", False),
        (["theme.mp3"], "NO_VIDEO_OTHER_FILES", False),
    ],
)
async def test_a_folder_without_a_video(service, media, names, reason, suggested):
    for name in names:
        media.write(f"Movies/Old (2000)/{name}")
    assert await _listed(service) == [
        (LeftoverKind.FOLDER, "Old (2000)", getattr(module, reason), suggested)
    ]
    await _remove(service)
    assert not any("Old" in path for path in media.left())


async def test_an_empty_folder_with_empty_folders_in_it(service, media):
    (media.root / "Shows/Old/Season 01").mkdir(parents=True)
    media.age()
    assert await _listed(service) == [(LeftoverKind.FOLDER, "Old", module.EMPTY_FOLDER, True)]
    assert (await _remove(service)).removed == 1
    assert (media.root / "Shows").is_dir() and not (media.root / "Shows/Old").exists()


@pytest.mark.parametrize(
    "video", ["a.mkv", "Season 01/a.iso", "VIDEO_TS/a.VOB", "a.mkv.!qB", ".medialab-1-a.mkv"]
)
async def test_a_folder_with_any_video_stays(service, media, video):
    media.write(f"Movies/Old/{video}")
    media.write("Movies/Old/movie.nfo")
    assert await _listed(service) == []


async def test_a_folder_that_cannot_be_read_stays(service, media, mocker):
    media.write("Movies/Old/movie.nfo")
    walk = os.walk

    def refuse(folder, onerror=None, **kwargs):
        if Path(folder).name == "Old":
            onerror(PermissionError(13, "no"))
        return walk(folder, onerror=onerror, **kwargs)

    mocker.patch.object(module.os, "walk", side_effect=refuse)
    assert await _listed(service) == []


async def test_texts_samples_and_programs_next_to_a_video(service, media, jellyfin_client):
    for name in ("RARBG.txt", "More.url", "sub/Dune.txt", "setup.exe", "Notes.pdf"):
        media.write(f"Movies/Dune (2021)/{name}")
    media.write("Movies/Dune (2021)/long.txt", module.TEXT_LIMIT_BYTES + 1)
    media.write("Movies/Dune (2021)/extras/dune-sample.mkv", 99)
    media.write("Movies/Dune (2021)/extras/dune-sample.nfo")
    media.write("Movies/Dune (2021)/extras/interview.mkv", 99)
    found = (await service.look()).leftovers
    assert {item.kind: item.files for item in found} == {
        LeftoverKind.TEXT: ["Movies/Dune (2021)/More.url", "Movies/Dune (2021)/RARBG.txt"],
        LeftoverKind.PROGRAM: ["Movies/Dune (2021)/setup.exe"],
        LeftoverKind.SAMPLE: [
            "Movies/Dune (2021)/extras/dune-sample.mkv",
            "Movies/Dune (2021)/extras/dune-sample.nfo",
        ],
    }
    assert all(item.suggested for item in found)
    result = await _remove(service)
    assert (result.removed, result.bytes_freed, result.problems) == (3, 139, [])
    left = media.left()
    assert MOVIE in left and "Movies/Dune (2021)/extras/interview.mkv" in left
    assert not any(name in path for path in left for name in ("RARBG", "sample", ".exe", ".url"))
    jellyfin_client.scan.assert_not_awaited()


async def test_a_large_or_only_sample_is_a_video(service, media):
    media.write("Movies/Dune (2021)/Sample.mkv", 100)
    media.write("Movies/Heat/Sample.mkv", 1)
    assert await _listed(service) == [(LeftoverKind.FOLDER, "Heat", module.ONLY_SAMPLE, False)]


@pytest.mark.parametrize(
    ("files", "reason", "suggested"),
    [
        ({"Dune.mkv": 1000, "a.nfo": 1}, "IN_LIBRARY", True),
        ({"Dune.mkv": 1000, "Sample.mkv": 5}, "IN_LIBRARY", True),
        ({"Dune.mkv": 1001}, "ONLY_COPY", False),
        ({"Dune.mkv": 1000, "Two.mkv": 7}, "ONLY_COPY", False),
        ({"Dune.mkv.!qB": 900}, "ONLY_COPY", False),
        ({"episode.exe": 5}, "DOWNLOAD_NO_VIDEO", True),
        ({"episode.rar": 5}, "DOWNLOAD_OTHER_FILES", False),
        ({"Dune.mkv": 1000, "book.pdf": 5}, "DOWNLOAD_OTHER_FILES", False),
    ],
)
async def test_a_download_left_in_staging(service, media, files, reason, suggested):
    for name, size in files.items():
        media.write(f"{STAGED}/{name}", size)
    assert await _listed(service) == [
        (LeftoverKind.DOWNLOAD, "Dune.2021.1080p-GRP", getattr(module, reason), suggested)
    ]
    await _remove(service)
    assert not (media.root / STAGED).exists() and (media.root / STAGED).parent.is_dir()


async def test_a_single_file_left_in_staging(service, media):
    media.write("_incoming/Shows/Dune.mkv", 1000)
    media.write("_incoming/Shows/.abc.parts")
    assert await _listed(service) == [(LeftoverKind.DOWNLOAD, "Dune.mkv", module.IN_LIBRARY, True)]
    await _remove(service)
    assert "_incoming/Shows/Dune.mkv" not in media.left() and MOVIE in media.left()


@pytest.mark.parametrize("status", [s for s in JobStatus if s not in module.SETTLED_STATUSES])
async def test_what_an_open_job_needs_is_not_listed(service, media, store, transfers, status):
    media.write(f"{STAGED}/setup.exe")
    media.write("Movies/Heat (1995)/movie.nfo")
    transfers.append(_torrent())
    _job(store, status, dest_path=str(media.root / "Movies/Heat (1995)"))
    assert await _listed(service) == []


@pytest.mark.parametrize("content", [STAGED, f"{STAGED}/Heat/Heat.mkv"])
async def test_what_a_torrent_holds_is_not_listed(service, media, transfers, content):
    media.write(f"{STAGED}/setup.exe")
    transfers.append(_torrent(content=media.root / content, state="stalledDL"))
    assert await _listed(service) == []


async def test_a_single_file_a_torrent_still_writes_is_not_listed(service, media, transfers):
    media.write("_incoming/Movies/Heat.mkv.!qB")
    transfers.append(
        _torrent(content=media.root / "_incoming/Movies/Heat.mkv", state="downloading")
    )
    assert await _listed(service) == []


async def test_what_changed_lately_is_not_listed(service, media):
    media.write("Movies/Old/movie.nfo", recent=True)
    media.write(f"{STAGED}/setup.exe", recent=True)
    media.write("Movies/Dune (2021)/RARBG.txt", recent=True)
    assert await _listed(service) == []


@pytest.mark.parametrize(
    "name", ["Heat.1995-GRP", "Dunes.2021-GRP", "GRP-Dune", "Dune.Part.Two.2024"]
)
async def test_the_same_size_in_another_title_is_no_copy(service, media, name):
    media.write(f"_incoming/Movies/{name}/a.mkv", 1000)
    assert [(item[1], item[3]) for item in await _listed(service)] == [(name, False)]


async def test_a_copy_is_found_through_the_job_that_placed_it(service, media, store):
    media.write("_incoming/Movies/Dune.2021.1080p-GRP/a.mkv", 7)
    media.write("Movies/Other name/a.mkv", 7)
    assert [item[3] for item in await _listed(service)] == [False]
    _job(store, JobStatus.DONE, dest_path=str(media.root / "Movies/Other name"))
    assert [item[3] for item in await _listed(service)] == [True]


@pytest.mark.parametrize("name", ["Dune.mkv.!qB", ".medialab-1-Dune.mkv"])
async def test_an_unfinished_file_is_no_copy(service, media, name):
    media.write(f"Movies/Dune (2021)/{name}", 77)
    media.write(f"{STAGED}/a.mkv", 77)
    assert [item[3] for item in await _listed(service)] == [False]


async def test_what_is_listed_itself_is_no_copy(service, media):
    media.write("Movies/Heat (1995)/Sample.mkv", 77)
    media.write("_incoming/Movies/Heat.1995/heat.mkv", 77)
    assert [item[3] for item in await _listed(service)] == [False, False]


async def test_an_episode_named_as_a_sample_is_not_suggested(service, media):
    media.write("Shows/S/Season 01/S.S01E04.mkv", 1000)
    media.write("Shows/S/Season 01/S.S01E05.The.Free.Sample.mkv", 9)
    media.write("_incoming/Shows/S.S01/S.S01E05.Sample.mkv", 8)
    media.write("_incoming/Shows/S.S01/S.S01E04.mkv", 1000)
    assert [(item[2], item[3]) for item in await _listed(service)] == [
        (module.SAMPLE_OR_EPISODE, False),
        (module.ONLY_COPY, False),
    ]


async def test_paths_in_use_are_compared_as_the_host_does(service, media, store):
    media.write("Movies/heat (1995)/movie.nfo")
    _job(store, JobStatus.NEEDS_ATTENTION, dest_path=str(media.root / "Movies/HEAT (1995)"))
    assert await _listed(service) == []


async def test_a_title_with_a_link_in_it_is_passed_over(service, media, mocker):
    media.write("Movies/Dune (2021)/RARBG.txt")
    media.write("Movies/Dune (2021)/Sample.mkv", 5)
    mocker.patch.object(Path, "is_symlink", lambda self: self.name == "RARBG.txt")
    assert await _listed(service) == []


async def test_deleting_never_follows_a_link_out(service, media, mocker):
    media.write("Movies/Old/movie.nfo")
    leads = module.leads_outside
    mocker.patch.object(
        module, "leads_outside", lambda p, root: p.name == "movie.nfo" or leads(p, root)
    )
    assert (await _remove(service)).removed == 0
    assert "Movies/Old/movie.nfo" in media.left()


async def test_a_file_that_vanishes_while_looking(service, media, mocker):
    media.write("Movies/Old/movie.nfo")
    media.write("Movies/Older/movie.nfo")
    found = module._found

    def vanished(kind, owner, *args, **kwargs):
        if owner.name == "Old":
            raise FileNotFoundError(2, "gone")
        return found(kind, owner, *args, **kwargs)

    mocker.patch.object(module, "_found", vanished)
    assert [item[1] for item in await _listed(service)] == ["Older"]


@pytest.mark.parametrize("state", ["stoppedDL", "pausedDL", "error", "missingFiles"])
async def test_an_unfinished_torrent_of_a_dismissed_job(service, store, transfers, state):
    transfers.append(_torrent(state=state))
    job = _job(store, JobStatus.DISMISSED)
    assert await _listed(service) == [
        (LeftoverKind.TORRENT, "Heat", module.TORRENT_INCOMPLETE, False)
    ]
    store.update_job(job.id, status=JobStatus.DONE)
    with store._cursor() as cur:
        cur.execute("UPDATE pipeline_job SET updated_at = '2026-01-01T00:00:00+00:00'")
    assert [item[3] for item in await _listed(service)] == [True]


@pytest.mark.parametrize("status", sorted(module.SETTLED_STATUSES))
async def test_a_torrent_whose_job_is_over(service, media, store, transfers, status):
    transfers.append(_torrent())
    _job(store, status)
    assert await _listed(service) == [(LeftoverKind.TORRENT, "Heat", module.TORRENT_OVER, True)]
    assert (await _remove(service)).removed == 1
    # The files stay, and are looked at on their own next time.
    service._torrent.remove_transfer.assert_awaited_once_with(HASH)


async def test_a_torrent_medialab_did_not_add(service, transfers):
    transfers.append(_torrent())
    assert await _listed(service) == [(LeftoverKind.TORRENT, "Heat", module.TORRENT_UNKNOWN, False)]


async def test_torrents_that_are_not_over(service, store, transfers):
    transfers += [
        _torrent(state=state, torrent_hash=f"{i:040x}")
        for i, state in enumerate(("downloading", "metaDL", "stalledDL", "moving", "checkingUP"))
    ]
    transfers.append(_torrent())
    _job(store, JobStatus.DONE, updated_at="2999-01-01T00:00:00+00:00")
    assert await _listed(service) == []


async def test_a_torrent_downloaded_again_belongs_to_the_new_job(service, store, transfers):
    transfers.append(_torrent())
    _job(store, JobStatus.DELETED)
    _job(store, JobStatus.DOWNLOADING)
    assert await _listed(service) == []


async def test_only_what_was_picked_goes(service, media):
    media.write("Movies/Old/movie.nfo")
    media.write("Movies/Dune (2021)/RARBG.txt")
    await _remove(service, LeftoverKind.TEXT)
    assert "Movies/Old/movie.nfo" in media.left()
    assert "Movies/Dune (2021)/RARBG.txt" not in media.left()


async def test_what_changed_since_is_kept_and_said(service, media):
    media.write("Movies/Old/movie.nfo")
    media.write("Movies/Older/movie.nfo")
    chosen = [item.fingerprint for item in (await service.look()).leftovers]
    media.write("Movies/Old/Old.mkv")
    result = await service.remove(LeftoversRemoveRequest(fingerprints=chosen))
    assert (result.removed, result.problems) == (1, [module.CHANGED.format(count=1)])
    assert "Movies/Old/movie.nfo" in media.left() and "Movies/Older" not in media.left()


async def test_a_file_that_comes_while_deleting_stays(service, media, mocker):
    media.write("Movies/Old/movie.nfo")
    delete = module._delete

    def late(item):
        (media.root / "Movies/Old/Old.mkv").write_bytes(b"x")
        return delete(item)

    mocker.patch.object(module, "_delete", side_effect=late)
    await _remove(service)
    assert "Movies/Old/Old.mkv" in media.left()


async def test_one_failure_does_not_stop_the_rest(service, media, transfers, mocker):
    media.write("Movies/Old/movie.nfo")
    media.write("Movies/Older/movie.nfo")
    transfers.append(_torrent())
    service._torrent.remove_transfer.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="away"
    )
    unlink = Path.unlink

    def locked(self, *args, **kwargs):
        if self.parent.name == "Old":
            raise PermissionError(13, "in use")
        unlink(self, *args, **kwargs)

    mocker.patch.object(Path, "unlink", locked)
    result = await _remove(service)
    assert result.removed == 1 and result.bytes_freed == 10
    assert result.problems == [module.NOT_DELETED.format(name="Old", count=1), "Heat: away"]
    assert "Movies/Older" not in media.left()


async def test_jellyfin_hears_about_folders_and_may_be_away(service, media, jellyfin_client):
    media.write("Movies/Old/movie.nfo")
    jellyfin_client.scan.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="away"
    )
    assert (await _remove(service)).problems == []
    jellyfin_client.scan.assert_awaited_once_with(
        path=str(media.root / "Movies/Old"), update_type="Deleted"
    )


async def test_a_missing_drive_is_said(service, media):
    (media.root / "Movies").rename(media.root / "away")
    (media.root / "Movies").mkdir()
    with pytest.raises(AppException) as refused:
        await service.look()
    assert refused.value.detail == module.NO_MEDIA


async def test_nothing_is_listed_when_qbittorrent_is_away(service, media, torrent_client):
    media.write("Movies/Old/movie.nfo")
    torrent_client.transfers.side_effect = AppException(
        status_code=502, code=ErrorCode.DOWNSTREAM_UNAVAILABLE, detail="away"
    )
    with pytest.raises(AppException):
        await service.look()


async def test_refused_while_tidy_names_is_halfway(service, media, mocker):
    media.write("Movies/Old/movie.nfo")
    halfway = mocker.patch.object(
        type(service._tidy), "is_halfway", new_callable=mocker.PropertyMock, return_value=False
    )
    chosen = [item.fingerprint for item in (await service.look()).leftovers]
    halfway.return_value = True
    with pytest.raises(AppException) as refused:
        await service.look()
    assert refused.value.detail == module.TIDY_BUSY
    with pytest.raises(AppException):
        await service.remove(LeftoversRemoveRequest(fingerprints=chosen))
    assert "Movies/Old/movie.nfo" in media.left()


@pytest.mark.parametrize(
    ("state", "halfway"),
    [(TidyState.CHECKING, True), (TidyState.MOVING, True), (TidyState.WAITING, False)],
)
def test_tidy_names_is_halfway(context, mocker, state, halfway):
    run = mocker.Mock(titles=[mocker.Mock(state=state)])
    mocker.patch.object(context.tidy, "last_run", return_value=run)
    assert context.tidy.is_halfway is halfway


def test_the_endpoints(app_client, media, transfers):
    media.write("Movies/Old/movie.nfo")
    url, wrong = "/api/v1/library/leftovers", {"X-API-Key": "wrong"}
    assert app_client.get(url, headers=wrong).status_code == 403
    [item] = app_client.get(url).json()["leftovers"]
    body = {"fingerprints": [item["fingerprint"]]}
    assert app_client.post(f"{url}/remove", json=body, headers=wrong).status_code == 403
    done = app_client.post(f"{url}/remove", json=body).json()
    assert done == {"removed": 1, "bytes_freed": 10, "problems": []}


class TestDeletingADownload:
    """Takes along what would be left over otherwise."""

    @pytest.fixture
    def delete(self, store, app_client, media):
        def run(media_type: MediaType, *placed: str) -> list[str]:
            job = store.create_job(
                torrent_hash=None, release_name="x", media_type=media_type, tmdb_id=1
            )
            paths = [str(media.root / path) for path in placed]
            store.update_job(
                job.id,
                status=JobStatus.DONE,
                seeding_removed_at="t",
                rename_plan=None,
                dest_path=str(media.root / Path(placed[0]).parts[0] / Path(placed[0]).parts[1]),
                placed_paths=json.dumps(paths),
            )
            plan = app_client.get(f"/api/v1/jobs/{job.id}/deletion-plan")
            response = app_client.delete(f"/api/v1/jobs/{job.id}")
            assert response.status_code == 200, response.text
            return sorted(
                Path(p).relative_to(media.root).as_posix() for p in plan.json()["placed_paths"]
            )

        return run

    def test_the_only_video_takes_its_folder(self, delete, media):
        for name in ("Heat.mkv", "Heat.eng.srt", "folder.jpg", "movie.nfo"):
            media.write(f"Movies/Heat/{name}")
        shown = delete(MediaType.MOVIE, "Movies/Heat/Heat.mkv")
        names = ("Heat.eng.srt", "Heat.mkv", "folder.jpg", "movie.nfo")
        assert shown == [f"Movies/Heat/{name}" for name in names]
        assert not (media.root / "Movies/Heat").exists() and MOVIE in media.left()

    def test_one_of_two_versions_takes_only_its_own(self, delete, media):
        for name in ("Heat - 4K.mkv", "Heat - 4K.nfo", "Heat - 1080p.mkv", "Heat - 1080p.srt"):
            media.write(f"Movies/Heat/{name}")
        media.write("Movies/Heat/folder.jpg")
        shown = delete(MediaType.MOVIE, "Movies/Heat/Heat - 4K.mkv")
        assert shown == ["Movies/Heat/Heat - 4K.mkv", "Movies/Heat/Heat - 4K.nfo"]
        assert {p.name for p in (media.root / "Movies/Heat").iterdir()} == {
            *("Heat - 1080p.mkv", "Heat - 1080p.srt", "folder.jpg")
        }

    def test_an_episode_and_then_the_last_one(self, delete, media):
        season = "Shows/Lost/Season 01"
        for path in (f"{season}/a.mkv", f"{season}/a.nfo", f"{season}/b.mkv", "Shows/Lost/t.nfo"):
            media.write(path)
        delete(MediaType.SHOW, f"{season}/a.mkv")
        assert {f"{season}/b.mkv", "Shows/Lost/t.nfo"} <= media.left()
        assert f"{season}/a.nfo" not in media.left()
        delete(MediaType.SHOW, f"{season}/b.mkv")
        assert "Shows/Lost" not in media.left() and "Shows" in media.left()

    @pytest.mark.parametrize("other", ["Heat 2/heat2.rar", "Score/score.flac", "notes.pdf"])
    def test_files_medialab_does_not_know_stay(self, delete, media, other):
        for path in ("Heat/Heat.mkv", "Heat/Heat.srt", "Heat/folder.jpg", other):
            media.write(f"Movies/Box/{path}")
        shown = delete(MediaType.MOVIE, "Movies/Box/Heat/Heat.mkv")
        assert shown == [f"Movies/Box/Heat/{n}" for n in ("Heat.mkv", "Heat.srt", "folder.jpg")]
        assert f"Movies/Box/{other}" in media.left()
        assert not (media.root / "Movies/Box/Heat").exists()

    def test_an_archive_next_to_the_video(self, delete, media):
        for name in ("Heat.mkv", "Heat.srt", "Heat2.rar", "folder.jpg"):
            media.write(f"Movies/Heat/{name}")
        shown = delete(MediaType.MOVIE, "Movies/Heat/Heat.mkv")
        assert shown == ["Movies/Heat/Heat.mkv", "Movies/Heat/Heat.srt"]
        assert {p.name for p in (media.root / "Movies/Heat").iterdir()} == {
            *("Heat2.rar", "folder.jpg")
        }

    def test_a_video_in_use_keeps_all_that_is_its(self, media, store, app_client, mocker):
        for name in ("Heat.mkv", "Heat.srt", "movie.nfo"):
            media.write(f"Movies/Heat/{name}")
        job = store.create_job(
            torrent_hash=None, release_name="x", media_type=MediaType.MOVIE, tmdb_id=1
        )
        placed = json.dumps([str(media.root / "Movies/Heat/Heat.mkv")])
        store.update_job(job.id, status=JobStatus.DONE, placed_paths=placed)
        mocker.patch.object(Path, "unlink", side_effect=PermissionError(13, "in use"))
        response = app_client.delete(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 409 and "playing" in response.text
        assert {p.name for p in (media.root / "Movies/Heat").iterdir()} == {
            *("Heat.mkv", "Heat.srt", "movie.nfo")
        }
        assert store.get_job_by_id(job.id).status is JobStatus.DONE

    def test_a_recorded_path_that_is_a_link(self, media, mocker):
        media.write("Movies/Heat/Heat.mkv")
        mocker.patch.object(Path, "is_symlink", lambda self: self.name == "Heat")
        with pytest.raises(AppException) as refused:
            deletion._delete_targets([media.root / "Movies/Heat"], media.root / "Movies")
        assert "link" in refused.value.detail
        assert "Movies/Heat/Heat.mkv" in media.left()

    def test_a_pack_that_fails_halfway_can_be_finished(self, media, mocker):
        season = "Shows/Lost/Season 01"
        for name in ("a.mkv", "a.srt", "b.mkv", "b.srt", "z.mkv"):
            media.write(f"{season}/{name}")
        targets = deletion._placed_targets(
            [str(media.root / season / name) for name in ("a.mkv", "b.mkv")], media.root / "Shows"
        )
        unlink = Path.unlink

        def locked(self, *args, **kwargs):
            if self.name == "b.mkv":
                raise PermissionError(13, "in use")
            unlink(self, *args, **kwargs)

        mocker.patch.object(Path, "unlink", locked)
        with pytest.raises(AppException):
            deletion._delete_targets(targets, media.root / "Shows")
        left = {p.name for p in (media.root / season).iterdir()}
        assert left == {"b.mkv", "b.srt", "z.mkv"}

    def test_files_that_are_gone_already(self, delete, media):
        media.write("Movies/Heat/movie.nfo")
        shown = delete(MediaType.MOVIE, "Movies/Heat/Heat.mkv")
        assert shown == ["Movies/Heat/Heat.mkv"] and "Movies/Heat/movie.nfo" in media.left()

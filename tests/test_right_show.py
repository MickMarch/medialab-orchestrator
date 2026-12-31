"""Whether a finished download can be for the show it was picked for, and what a
person can do about one that may not be. See part 3 of ``docs/specs/right-show.md``."""

from __future__ import annotations

import subprocess
from pathlib import Path

import av
import pytest
from household_helpers import ALEX, SAM, SHOW
from medialab_contracts import (
    STAGING_SUBDIR,
    Episode,
    MediaType,
    SeriesEpisodesResponse,
    ShowOrigin,
)
from test_attention import follow_show, ours, press

from medialab_orchestrator.core.errors import ErrorCode
from medialab_orchestrator.services import media_facts
from medialab_orchestrator.services import worker as worker_module
from medialab_orchestrator.services.languages import language_of
from medialab_orchestrator.services.media_facts import FileFacts, read_facts
from medialab_orchestrator.services.right_show import CheckedFile, listed_minutes, why_wrong
from medialab_orchestrator.store import JobStatus, Verdict

CZECH = ShowOrigin(tmdb_id=1, countries=["CZ"], original_language="cs")
CZECH_SHARED = CZECH.model_copy(update={"shares_name": True})
ENGLISH = ShowOrigin(tmdb_id=2, countries=["US"], original_language="en", shares_name=True)
RATE = 8000
HASH = "7" * 40
PICKED = "Love.Island.S01E01.1080p.WEB"


def checked(*sound: str, minutes: float | None = 45, listed: int | None = 45) -> CheckedFile:
    return CheckedFile(FileFacts(sound, minutes), listed)


# The rules


@pytest.mark.parametrize(
    ("file", "origin", "why"),
    [
        (checked("cze"), CZECH_SHARED, None),
        (checked("eng"), CZECH, None),
        (checked("spa", "eng"), CZECH, None),
        (checked("spa"), CZECH, "the sound is Spanish, not Czech"),
        (checked("spa", "spa", "ita"), ENGLISH, "the sound is Spanish and Italian, not English"),
        (
            checked("eng"),
            CZECH_SHARED,
            "the sound is English, not Czech, and another show has the same name",
        ),
        (checked("eng", "ces"), CZECH_SHARED, None),
        (checked("eng"), ENGLISH, None),
        (checked("spa", ""), CZECH, None),
        (checked("und"), CZECH, None),
        (checked(), CZECH, None),
        (checked("spa"), ShowOrigin(tmdb_id=1), None),
        (checked("cze", minutes=22), CZECH, "it runs 22 minutes instead of 45"),
        (checked("cze", minutes=22.5), CZECH, None),
        (checked("cze", minutes=90), CZECH, None),
        (checked("cze", minutes=91), CZECH, "it runs 91 minutes instead of 45"),
        (checked("cze", minutes=5, listed=None), CZECH, None),
        (checked("cze", minutes=None), CZECH, None),
        (CheckedFile(None, 45), CZECH, None),
    ],
)
def test_one_file(file, origin, why):
    assert why_wrong([file], origin) == why


@pytest.mark.parametrize(
    ("wrong", "right", "is_held"), [(3, 2, True), (2, 2, False), (1, 9, False)]
)
def test_most_of_a_pack_must_be_wrong(wrong, right, is_held):
    files = [checked("spa")] * wrong + [checked("cze")] * right
    assert (why_wrong(files, CZECH) is not None) is is_held


def test_a_pack_names_its_most_common_reason():
    files = [checked("cze", minutes=10), checked("spa"), checked("spa")]
    assert why_wrong(files, CZECH) == "the sound is Spanish, not Czech"


def test_a_file_with_two_episodes_is_as_long_as_both():
    episodes = [
        Episode(season=1, episode=1, runtime_minutes=40),
        Episode(season=1, episode=2, runtime_minutes=50),
        Episode(season=1, episode=3),
    ]
    assert listed_minutes(episodes, {(1, 1), (1, 2)}) == 90
    assert listed_minutes(episodes, {(1, 2), (1, 3)}) is None
    assert listed_minutes(episodes, {(9, 9)}) is None


@pytest.mark.parametrize(
    ("tag", "language"),
    [("eng", "en"), ("en-US", "en"), ("GER", "de"), ("deu", "de"), ("pt_BR", "pt"), ("nob", "no")]
    + [("und", None), ("", None), (None, None), ("xyz", None)],
)
def test_language_tags(tag, language):
    assert language_of(tag) == language


# Reading files


def video(path: Path, *languages: str, seconds: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(path), "w", format="matroska") as container:
        tracks = [container.add_stream("pcm_s16le", rate=RATE) for _ in languages]
        for track, language in zip(tracks, languages, strict=True):
            track.metadata["language"] = language
            track.layout = "mono"
        for track in tracks:
            for second in range(seconds):
                frame = av.AudioFrame(format="s16", layout="mono", samples=RATE)
                frame.planes[0].update(bytes(frame.planes[0].buffer_size))
                frame.sample_rate, frame.pts = RATE, second * RATE
                container.mux(track.encode(frame))
            container.mux(track.encode(None))
    return path


def test_real_files_are_read(tmp_path):
    good = video(tmp_path / "Žluťoučký kůň.mkv", "cze", "eng", seconds=3)
    broken = tmp_path / "broken.mkv"
    broken.write_bytes(b"not a video")
    facts = read_facts([broken, good, tmp_path / "gone.mkv"])
    assert list(facts) == [good]
    assert facts[good].sound == ("cze", "eng")
    assert facts[good].minutes == pytest.approx(3 / 60, abs=0.01)


def test_a_file_cannot_point_to_another(tmp_path):
    video(tmp_path / "real.mkv", "eng")
    lure = tmp_path / "lure.mkv"
    lure.write_text("ffconcat version 1.0\nfile real.mkv\n")
    playlist = tmp_path / "playlist.mkv"
    playlist.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:9\n#EXTINF:9,\nreal.mkv\n#EXT-X-ENDLIST\n")
    assert read_facts([lure, playlist]) == {}


def test_what_was_read_before_the_time_ran_out_counts(mocker, tmp_path):
    late = subprocess.TimeoutExpired("x", 1, output=b'[0, ["eng"], 45.0]\n[1, ["e')
    mocker.patch.object(media_facts.subprocess, "run", side_effect=late)
    first, second = tmp_path / "a.mkv", tmp_path / "b.mkv"
    assert read_facts([first, second]) == {first: FileFacts(("eng",), 45.0)}


# Holding a download


@pytest.fixture
def island(home, finds, tmp_path, mocker):
    """The Czech Love Island, 45 minutes an episode, with a download that was picked."""
    finds(1)
    home.jellyfin.scan.return_value = None
    mocker.patch.object(worker_module.config, "media_mount_path", str(tmp_path))
    home.torrent.show_origin.return_value = CZECH_SHARED.model_copy(update={"tmdb_id": SHOW})
    home.torrent.series_episodes.return_value = SeriesEpisodesResponse(
        tmdb_id=SHOW, seasons=[], episodes=[Episode(season=1, episode=1)]
    )
    home.torrent.tmdb_detail.return_value = {
        "data": {"name": "Love Island", "first_air_date": "2021-09-01"}
    }
    return home


def downloaded(home, tmp_path, *languages, picked_name: str | None = PICKED, owner=ALEX):
    root = tmp_path / STAGING_SUBDIR / "Shows" / PICKED
    video(root / f"{PICKED}.mkv", *languages)
    job = home.store.create_job(
        release_name=PICKED,
        media_type=MediaType.SHOW,
        tmdb_id=SHOW,
        season=1,
        episode=1,
        torrent_hash=HASH,
        status=JobStatus.DOWNLOADING,
        added_by=owner,
        picked_name=picked_name,
    )
    return job, root


async def test_another_show_is_held(call, island, tmp_path):
    job, root = downloaded(island, tmp_path, "eng")
    held = await island.worker.process(HASH)
    assert (held.status, held.placed_paths, held.rename_plan) == (
        JobStatus.NEEDS_ATTENTION,
        [],
        None,
    )
    assert list(root.iterdir())
    assert not (tmp_path / "Shows").exists()
    [item] = ours(call)
    assert item["cause"] == "MAY_BE_WRONG"
    assert item["text"] == (
        "Alex is waiting for Love Island S1 E1. It was downloaded, but may be another show: "
        "the sound is English, not Czech, and another show has the same name. "
        f"The download is called {PICKED}."
    )
    assert item["actions"] == ["right_show", "wrong_show"]
    [own] = ours(call, ALEX)
    assert own["text"].startswith("Love Island S1 E1 was downloaded, but may be another show")
    assert own["actions"] == ["right_show", "wrong_show", "ask_admin"]
    refused = call(SAM, "POST", f"/jobs/{job.id}/retry")
    assert refused.json()["code"] == ErrorCode.JOB_NOT_RETRYABLE.value


@pytest.mark.parametrize(("sound", "picked_name"), [("cze", PICKED), ("eng", None)])
async def test_what_fits_or_a_person_chose_is_placed(island, tmp_path, sound, picked_name):
    downloaded(island, tmp_path, sound, picked_name=picked_name)
    assert (await island.worker.process(HASH)).status is JobStatus.DONE


async def test_a_show_that_cannot_be_looked_up_is_tried_again(island, tmp_path):
    island.torrent.show_origin.side_effect = OSError("down")
    downloaded(island, tmp_path, "eng")
    assert (await island.worker.process(HASH)).status is JobStatus.FAILED


async def test_the_right_one_goes_into_the_library(call, island, tmp_path):
    job, _ = downloaded(island, tmp_path, "eng")
    await island.worker.process(HASH)
    answer = press(call, f"job-{job.id}", "right_show", ALEX).json()["text"]
    assert answer == "Love Island S1 E1 is ready to watch."
    after = island.store.get_job_by_id(job.id)
    assert (after.status, after.verdict) == (JobStatus.DONE, Verdict.RIGHT)
    assert ours(call) == []


async def test_the_wrong_one_is_looked_for_again_by_auto_download(call, island, tmp_path, mocker):
    follow_show(island)
    job, root = downloaded(island, tmp_path, "eng")
    island.watchlist.record_submission(SHOW, 1, 1, job.id)
    await island.worker.process(HASH)
    wake = mocker.patch.object(island.follow_poller, "wake")
    answer = press(call, f"job-{job.id}", "wrong_show", ALEX).json()["text"]
    assert answer == "It is deleted. Another copy of Silo S1 E1 is looked for."
    assert not root.exists()
    assert island.watchlist.submissions(SHOW) == {}
    wake.assert_called_once_with(SHOW)

    after = island.store.get_job_by_id(job.id)
    assert (after.status, after.verdict) == (JobStatus.DELETED, Verdict.WRONG)
    # The name on disk can be another one than the name it was found by.
    browse = mocker.Mock(title="Love Island", year="2021", tmdb_id=SHOW)
    assert island.follow_poller._identity(browse)["exclude"] == [HASH, PICKED]


async def test_the_wrong_one_is_replaced_when_auto_download_does_not(call, island, tmp_path):
    job, root = downloaded(island, tmp_path, "eng")
    await island.worker.process(HASH)
    answer = press(call, f"job-{job.id}", "wrong_show").json()["text"]
    assert answer == "Another copy of Love Island S1 E1 is on its way."
    assert not root.exists()
    assert island.torrent.pick_torrent.await_args.kwargs["exclude"] == [HASH, PICKED]
    replacement = island.store.get_job_by_id(island.store.redone_by([job.id])[job.id])
    assert replacement.picked_name == replacement.release_name


async def test_without_another_copy_the_wrong_one_is_deleted_all_the_same(call, island, tmp_path):
    island.torrent.pick_torrent.return_value = None
    job, root = downloaded(island, tmp_path, "eng")
    await island.worker.process(HASH)
    answer = press(call, f"job-{job.id}", "wrong_show", ALEX).json()["text"]
    assert answer == "It is deleted. No other good copy can be found right now."
    assert not root.exists()
    assert ours(call) == []


async def test_a_failed_search_keeps_the_question(call, island, tmp_path):
    job, root = downloaded(island, tmp_path, "eng")
    await island.worker.process(HASH)
    island.torrent.pick_torrent.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        press(call, f"job-{job.id}", "wrong_show")
    assert root.exists()
    assert ours(call)[0]["actions"] == ["right_show", "wrong_show"]

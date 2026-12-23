"""What Tidy names would do to a library. Nothing here may touch the disk."""

from pathlib import Path

import pytest
from medialab_contracts import LibraryFile, LibraryTitle, MediaType

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services import tidy_plan
from medialab_orchestrator.services.tidy_plan import LibraryEntry, plan_library, preview

DUNE = "Dune (2021) [tmdbid-438631]"
SHOW = "Show (2019) [tmdbid-77]"


@pytest.fixture
def media(tmp_path: Path, mocker):
    mocker.patch.object(config, "media_mount_path", str(tmp_path))
    mocker.patch.object(config, "media_host_dir", str(tmp_path))
    for name in ("Movies", "Shows"):
        (tmp_path / name).mkdir()
    return tmp_path


def _touch(*paths: Path) -> None:
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)


def _movie(path: Path, *more: Path, item="a", tmdb_id=438631, year=2021, title="Dune", res="1080p"):
    _touch(*(p for p in (path, *more) if not p.exists()))
    files = [LibraryFile(path=str(p), resolution=res) for p in (path, *more)]
    return LibraryEntry(
        title=LibraryTitle(
            item_id=item * 32,
            media_type=MediaType.MOVIE,
            title=title,
            year=year,
            tmdb_id=tmdb_id,
            path=str(path),
        ),
        files=files,
    )


def _show(folder: Path, episodes: dict[str, tuple[int | None, int | None]], item="b"):
    _touch(*(folder / name for name in episodes))
    return LibraryEntry(
        title=LibraryTitle(
            item_id=item * 32,
            media_type=MediaType.SHOW,
            title="Show",
            year=2019,
            tmdb_id=77,
            path=str(folder),
        ),
        files=[
            LibraryFile(path=str(folder / name), season=s, episode=e, resolution="1080p")
            for name, (s, e) in episodes.items()
        ],
    )


def _moves(*library: LibraryEntry) -> dict[str, str]:
    return {m.old: m.new for t in preview(plan_library(library)).titles for m in t.moves}


def _reason(*library: LibraryEntry) -> str | None:
    return preview(plan_library(library)).titles[0].left_alone


def test_a_release_folder_gets_the_documented_name_and_keeps_everything(media):
    folder = media / "Movies" / "Dune.2021.2160p.WEB-DL-GRP"
    video = folder / "Dune.2021.2160p.WEB-DL-GRP.mkv"
    _touch(folder / "movie.nfo", folder / "Dune.2021.2160p.WEB-DL-GRP.en.srt")
    _touch(folder / "Dune.2021.2160p.WEB-DL-GRP.trickplay" / "320" / "0.jpg", folder / "Subs/a.srt")
    old = f"Movies/{folder.name}".removeprefix("Movies/")
    stem = f"{DUNE}/{DUNE} - 2160p"
    assert _moves(_movie(video)) == {
        f"{old}/{old}.mkv": f"{stem}.mkv",
        f"{old}/{old}.en.srt": f"{stem}.en.srt",
        f"{old}/{old}.trickplay": f"{stem}.trickplay",
        f"{old}/movie.nfo": f"{DUNE}/movie.nfo",
        f"{old}/Subs": f"{DUNE}/Subs",
    }


def test_a_tidy_title_is_only_counted(media):
    found = preview(plan_library([_movie(media / "Movies" / DUNE / f"{DUNE} - 1080p.mkv")]))
    assert (found.titles, found.tidy_count) == ([], 1)


def test_two_copies_of_a_movie_are_joined(media):
    new = _movie(media / "Movies" / DUNE / f"{DUNE} - 1080p.mp4", item="c")
    old = _movie(media / "Movies/Dune.2021.2160p/Dune.2021.2160p.mkv", res="4K")
    _touch(media / "Movies" / DUNE / "movie.nfo", media / "Movies/Dune.2021.2160p/movie.nfo")
    [title] = preview(plan_library([old, new])).titles
    assert [(m.old, m.new) for m in title.moves] == [
        ("Dune.2021.2160p/Dune.2021.2160p.mkv", f"{DUNE}/{DUNE} - 2160p.mkv")
    ]
    assert len(title.item_ids) == 2
    assert title.notes == [tidy_plan.KEPT_BEHIND.format(name="movie.nfo")]


def test_two_copies_of_one_quality_get_different_names(media):
    one = _movie(media / "Movies/Dune.A/Dune.2021.1080p.A.mkv")
    two = _movie(media / "Movies/Dune.B/Dune.2021.1080p.B.mkv", item="c")
    assert sorted(_moves(one, two).values()) == [
        f"{DUNE}/{DUNE} - 1080p (2).mkv",
        f"{DUNE}/{DUNE} - 1080p.mkv",
    ]


def test_a_movie_without_a_folder_takes_only_its_own_files(media):
    root = media / "Movies"
    _touch(root / "Dune.2021.en.srt", root / "other.txt", root / "Dune.2021.Making.Of.mkv")
    moves = _moves(_movie(root / "Dune.2021.mkv"))
    assert set(moves) == {"Dune.2021.mkv", "Dune.2021.en.srt"}
    assert moves["Dune.2021.mkv"] == f"{DUNE}/{DUNE} - 1080p.mkv"


@pytest.mark.parametrize(
    ("change", "reason"),
    [({"tmdb_id": None}, tidy_plan.NO_MATCH), ({"year": None}, tidy_plan.NO_YEAR)],
)
def test_without_a_match_or_year_nothing_is_renamed(media, change, reason):
    assert _reason(_movie(media / "Movies/Dune/Dune.mkv", **change)) == reason


def test_a_movie_without_a_folder_leaves_what_only_starts_like_it(media):
    root = media / "Movies"
    alien = _movie(root / "Dune.mkv")
    folder = root / "Dune.Part.Two.2024"
    _touch(folder / "Dune.Part.Two.2024.mkv", root / "Dune.Drifter.mkv", root / "Dune.Drifter.srt")
    _touch(root / "Dune.srt", root / "Dune.trickplay/1.jpg")
    assert set(_moves(alien)) == {"Dune.mkv", "Dune.srt", "Dune.trickplay"}


def test_labels_that_are_there_stay(media):
    folder = media / "Movies" / DUNE
    names = [f"{DUNE}{label}.mkv" for label in (" - 1080p", " - 1080p (2)", " - Final Cut", "")]
    assert _moves(_movie(*(folder / name for name in names))) == {}
    old = media / "Movies" / "Arrival (2016)"
    first, *more = (old / f"Arrival (2016) - {x}.mkv" for x in ("Final Cut", "4K", "1080p (2)"))
    new = "Arrival (2016) [tmdbid-5]"
    moves = _moves(_movie(first, *more, item="c", tmdb_id=5, year=2016, title="Arrival"))
    assert set(moves.values()) == {
        f"{new}/{new} - {label}.mkv" for label in ("Final Cut", "2160p", "1080p (2)")
    }


def test_a_video_jellyfin_does_not_list_keeps_its_name_to_itself(media):
    folder = media / "Movies" / DUNE
    _touch(folder / f"{DUNE} - 1080p.mkv")
    assert _moves(_movie(folder / "Dune.2021.1080p.mkv")) == {
        f"{DUNE}/Dune.2021.1080p.mkv": f"{DUNE}/{DUNE} - 1080p (2).mkv"
    }


def test_a_folder_that_differs_only_in_case_is_kept(media):
    folder = media / "Movies" / DUNE.upper()
    assert _moves(_movie(folder / f"{DUNE.upper()} - 1080p.mkv")) == {}


def test_a_folder_with_another_title_is_left_alone(media):
    one = _movie(media / "Movies/Pack/Dune.mkv")
    two = _movie(media / "Movies/Pack/Arrival.mkv", item="c", tmdb_id=1, title="Arrival")
    found = preview(plan_library([one, two])).titles
    assert [t.left_alone for t in found] == [
        tidy_plan.SHARED.format(title="Dune"),
        tidy_plan.SHARED.format(title="Arrival"),
    ]


def test_parts_discs_and_a_taken_name_are_left_alone(media):
    movies = media / "Movies"
    assert _reason(_movie(movies / "Dune/Dune-cd1.avi")) == tidy_plan.PARTS
    assert _reason(_movie(movies / "Disc/VIDEO_TS/VTS_01_1.VOB")) == tidy_plan.DISC
    (movies / DUNE).mkdir()
    assert _reason(_movie(movies / "Old/Dune.mkv")) == tidy_plan.TAKEN.format(name=DUNE)


def test_a_title_outside_the_media_folder_is_left_alone(media, tmp_path_factory):
    assert _reason(_movie(tmp_path_factory.mktemp("usb") / "Dune.mkv")) == tidy_plan.OUTSIDE


def test_a_show_gets_season_folders_and_episode_names(media):
    folder = media / "Shows" / "Show.S01.1080p-GRP"
    show = _show(
        folder,
        {"Season 1/show.s01e01.mkv": (1, 1), "Season 1/show.s01e02.mkv": (1, 2), "sp.mkv": (0, 3)},
    )
    _touch(folder / "Season 1/show.s01e01.en.srt", folder / "Season 1/season.nfo")
    _touch(folder / "tvshow.nfo", folder / "extras/a.mkv")
    old, first = folder.name, f"{SHOW}/Season 01/Show S01E01 - 1080p"
    assert _moves(show) == {
        f"{old}/Season 1/show.s01e01.mkv": f"{first}.mkv",
        f"{old}/Season 1/show.s01e01.en.srt": f"{first}.en.srt",
        f"{old}/Season 1/show.s01e02.mkv": f"{SHOW}/Season 01/Show S01E02 - 1080p.mkv",
        f"{old}/Season 1/season.nfo": f"{SHOW}/Season 01/season.nfo",
        f"{old}/sp.mkv": f"{SHOW}/Season 00/Show S00E03 - 1080p.mkv",
        f"{old}/tvshow.nfo": f"{SHOW}/tvshow.nfo",
        f"{old}/extras": f"{SHOW}/extras",
    }


def test_an_episode_in_doubt_keeps_its_name_in_the_renamed_folder(media):
    show = _show(media / "Shows/Show", {"Season 01/a.mkv": (1, 1), "Season 01/b.mkv": (None, None)})
    [title] = preview(plan_library([show])).titles
    assert next(m.new for m in title.moves if m.old.endswith("b.mkv")) == f"{SHOW}/Season 01/b.mkv"
    assert title.notes == [tidy_plan.KEPT_EPISODE.format(name="b.mkv")]


def test_an_episode_that_says_something_else_keeps_its_name(media):
    show = _show(media / "Shows/Show", {"Season 02/Show S02E05.mkv": (1, 17)})
    [title] = preview(plan_library([show])).titles
    assert [m.new for m in title.moves] == [f"{SHOW}/Season 02/Show S02E05.mkv"]
    assert title.notes == [tidy_plan.KEPT_IN_DOUBT.format(name="Show S02E05.mkv", code="S01E17")]


def test_two_copies_of_an_episode_stay_as_they_are(media):
    names = [f"Season 01/Show S01E01 - 1080p{n}.mkv" for n in ("", " (2)")]
    assert _moves(_show(media / "Shows" / SHOW, dict.fromkeys(names, (1, 1)))) == {}


def test_a_season_folder_with_only_leftovers_is_joined_with_the_new_one(media):
    folder = media / "Shows" / "Show"
    show = _show(folder, {"show.s01e01.mkv": (1, 1)})
    _touch(folder / "Season 01" / "notes.txt")
    assert _moves(show) == {
        "Show/show.s01e01.mkv": f"{SHOW}/Season 01/Show S01E01 - 1080p.mkv",
        "Show/Season 01/notes.txt": f"{SHOW}/Season 01/notes.txt",
    }


def test_one_file_with_two_episodes(media):
    show = _show(media / "Shows/Show", {"Season 01/a.mkv": (1, 1)})
    show.files.append(show.files[0].model_copy(update={"episode": 2}))
    assert list(_moves(show).values()) == [f"{SHOW}/Season 01/Show S01E01-E02 - 1080p.mkv"]


def test_planning_changes_nothing_and_a_change_shows_in_the_fingerprint(media):
    movie = _movie(media / "Movies/Dune/Dune.mkv")
    before = sorted(media.rglob("*"))
    [first] = preview(plan_library([movie])).titles
    assert sorted(media.rglob("*")) == before
    _touch(media / "Movies/Dune/new.srt")
    [second] = preview(plan_library([movie])).titles
    assert first.fingerprint != second.fingerprint

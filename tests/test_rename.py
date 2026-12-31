"""Rename planning to Jellyfin's layout (pure, no disk) and the mover (tmp_path)."""

import shutil
from pathlib import Path

import pytest
from medialab_contracts import MediaType

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.services import rename as rename_module
from medialab_orchestrator.services.rename import (
    EXTRAS_DIR,
    EpisodeUnparseableError,
    MediaFile,
    RenameIncompleteError,
    RenamePlan,
    apply_plan,
    dump_plan,
    episode_stem,
    list_files,
    load_plan,
    parse_episode,
    plan_rename,
    sanitize_title,
    title_dir,
    unfinished_copies,
)

SHOWS = Path("/media/Shows")
MOVIES = Path("/media/Movies")
GB = 1_000_000_000


def _files(source: Path, *names: str, size: int = GB) -> list[MediaFile]:
    return [MediaFile(path=source / n, size=size) for n in names]


def _moves(plan: RenamePlan) -> dict[Path, Path]:
    return dict(plan.moves)


class TestTitle:
    @pytest.mark.parametrize(
        ("raw", "clean"),
        [
            ("Mission: Impossible", "Mission Impossible"),
            ('What/If? "Quoted" <b>', "WhatIf Quoted b"),
            ("  Two   Spaces ", "Two Spaces"),
            ("Ends with dot.", "Ends with dot"),
            ("Plain Title", "Plain Title"),
        ],
    )
    def test_sanitize(self, raw: str, clean: str):
        assert sanitize_title(raw) == clean

    def test_title_dir_with_and_without_year(self):
        assert title_dir("The Show", 2020) == "The Show (2020)"
        assert title_dir("The Show", 0) == "The Show"


class TestParseEpisode:
    @pytest.mark.parametrize(
        ("name", "season", "episodes"),
        [
            ("Show.Name.S01E02.1080p.WEB-DL.x264-GROUP.mkv", 1, [2]),
            ("Show Name - 1x03 - Title.mkv", 1, [3]),
            ("Show.Name.S01E01E02.1080p.mkv", 1, [1, 2]),
            ("Show.Name.S01E01-E02.1080p.mkv", 1, [1, 2]),
            ("show.name.s00e05.special.mkv", 0, [5]),
            ("Show (2019) - S10E12 - Finale.mkv", 10, [12]),
            ("[Judas] JUJUTSU KAISEN - S03E01v2.mkv", 3, [1]),
            ("Show.Name.S01E02v3.1080p.mkv", 1, [2]),
        ],
    )
    def test_parses(self, name: str, season: int, episodes: list[int]):
        assert parse_episode(name) == (season, episodes)

    @pytest.mark.parametrize(
        "name", ["Show.Name.S01.1080p.GROUP.mkv", "Movie.Name.2020.1080p.mkv", "sample.mkv"]
    )
    def test_unparseable(self, name: str):
        with pytest.raises(EpisodeUnparseableError):
            parse_episode(name)

    def test_episode_stem(self):
        assert episode_stem("The Show", 1, [2]) == "The Show S01E02"
        assert episode_stem("The Show", 1, [1, 2]) == "The Show S01E01-E02"
        assert episode_stem("The Show", 0, [5]) == "The Show S00E05"


class TestPlanShow:
    def test_season_pack_places_every_episode(self):
        source = SHOWS / "Show.Name.S01.1080p.GROUP"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show Name",
            year=2019,
            files=_files(source, "Show.Name.S01E01.1080p.mkv", "Show.Name.S01E02.1080p.mkv"),
        )
        season = SHOWS / "Show Name (2019)" / "Season 01"
        assert plan.source == source
        assert plan.scan_dir == SHOWS / "Show Name (2019)"
        assert _moves(plan) == {
            source / "Show.Name.S01E01.1080p.mkv": season / "Show Name S01E01 - 1080p.mkv",
            source / "Show.Name.S01E02.1080p.mkv": season / "Show Name S01E02 - 1080p.mkv",
        }

    def test_multi_season_nested_pack_places_by_each_files_season(self):
        source = SHOWS / "Show.S01-S02"
        files = [
            MediaFile(path=source / "S01" / "Show.S01E01.mkv", size=GB),
            MediaFile(path=source / "S02" / "Show.S02E01.mkv", size=GB),
        ]
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=files,
        )
        moves = _moves(plan)
        assert moves[source / "S01" / "Show.S01E01.mkv"].parent.name == "Season 01"
        assert moves[source / "S02" / "Show.S02E01.mkv"].parent.name == "Season 02"

    def test_multi_episode_and_specials(self):
        source = SHOWS / "Show.S01"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E01-E02.mkv", "Show.S00E01.Pilot.mkv"),
        )
        moves = _moves(plan)
        assert moves[source / "Show.S01E01-E02.mkv"].name == "Show S01E01-E02.mkv"
        assert moves[source / "Show.S00E01.Pilot.mkv"] == (
            SHOWS / "Show (2019)" / "Season 00" / "Show S00E01.mkv"
        )

    def test_subtitles_follow_their_video_keeping_language_suffix(self):
        source = SHOWS / "Show.S01"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=[
                MediaFile(path=source / "Show.S01E01.1080p.mkv", size=GB),
                MediaFile(path=source / "Show.S01E01.1080p.en.srt", size=10),
                MediaFile(path=source / "Show.S01E01.1080p.srt", size=10),
            ],
        )
        moves = _moves(plan)
        season = SHOWS / "Show (2019)" / "Season 01"
        assert moves[source / "Show.S01E01.1080p.en.srt"] == season / "Show S01E01 - 1080p.en.srt"
        assert moves[source / "Show.S01E01.1080p.srt"] == season / "Show S01E01 - 1080p.srt"

    def test_non_media_files_are_not_moved(self):
        source = SHOWS / "Show.S01"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E01.mkv", "Show.S01E01.nfo", "cover.jpg", "RARBG.txt"),
        )
        assert [src.name for src, _ in plan.moves] == ["Show.S01E01.mkv"]

    def test_unparseable_video_goes_to_extras_and_is_reported(self):
        # A pack with a bonus movie must not block the episodes; the extra is
        # placed where Jellyfin lists extras and named on the plan.
        source = SHOWS / "Show.S01"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E01.mkv", "Final/Show.Bonus.Featurette.mkv"),
        )
        series = SHOWS / "Show (2019)"
        assert _moves(plan) == {
            source / "Show.S01E01.mkv": series / "Season 01" / "Show S01E01.mkv",
            source / "Final/Show.Bonus.Featurette.mkv": series
            / EXTRAS_DIR
            / "Show.Bonus.Featurette.mkv",
        }
        assert plan.extras == (source / "Final/Show.Bonus.Featurette.mkv",)

    def test_well_named_pack_has_no_extras(self):
        source = SHOWS / "Show.S01"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E01.mkv"),
        )
        assert plan.extras == ()

    def test_no_parseable_episode_at_all_fails_the_job(self):
        # Every video unparseable means a badly named pack, not a pack with
        # extras: still loud, still the whole job.
        source = SHOWS / "Show.S01"
        with pytest.raises(AppException) as exc:
            plan_rename(
                media_type=MediaType.SHOW,
                media_root=SHOWS,
                release_name=source.name,
                source=source,
                title="Show",
                year=2019,
                files=_files(source, "Show.Bonus.Featurette.mkv", "info.mkv"),
            )
        assert exc.value.code is ErrorCode.EPISODE_UNPARSEABLE
        assert "Show.Bonus.Featurette.mkv" in exc.value.detail
        assert "info.mkv" in exc.value.detail

    def test_single_file_torrent(self):
        single = SHOWS / "Show.S01E05.1080p.mkv"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=single.name,
            title="Show",
            year=2019,
            files=[MediaFile(path=single, size=GB)],
        )
        assert _moves(plan) == {
            single: SHOWS / "Show (2019)" / "Season 01" / "Show S01E05 - 1080p.mkv"
        }

    def test_title_is_sanitised_in_paths(self):
        source = SHOWS / "Show.S01"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Mission: Impossible",
            year=2019,
            files=_files(source, "Show.S01E01.mkv"),
        )
        dest = next(iter(_moves(plan).values()))
        assert (
            dest
            == SHOWS / "Mission Impossible (2019)" / "Season 01" / "Mission Impossible S01E01.mkv"
        )


class TestFolderFallback:
    """A video whose name carries no episode takes it from the nearest parent
    folder that does, then from the release name. One video per code."""

    def test_episode_from_the_download_folder_name(self):
        source = SHOWS / "Rick.and.Morty.S09E05.Jer.Bud.1080p.WEB.H264-FLUX"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Rick and Morty",
            year=2013,
            files=_files(source, "info/info.mkv"),
        )
        series = SHOWS / "Rick and Morty (2013)"
        assert _moves(plan) == {
            source / "info/info.mkv": series / "Season 09" / "Rick and Morty S09E05 - 1080p.mkv",
        }
        assert plan.extras == ()

    def test_nearest_parent_folder_wins(self):
        # The episode folder, not the pack folder, names the file inside it.
        source = SHOWS / "Show.S01.1080p-GRP"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E01-GRP/info.mkv", "Show.S01E02-GRP/info.mkv"),
        )
        series = SHOWS / "Show (2019)"
        assert _moves(plan) == {
            source / "Show.S01E01-GRP/info.mkv": series / "Season 01" / "Show S01E01 - 1080p.mkv",
            source / "Show.S01E02-GRP/info.mkv": series / "Season 01" / "Show S01E02 - 1080p.mkv",
        }

    def test_release_name_is_the_last_resort(self):
        # A bare file named by the torrent, not by its folder: the release
        # name the user picked carries the code.
        single = SHOWS / "info[EZTVx.to].mkv"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name="Rick and Morty S09E05 1080p WEB H264-FLUX",
            source=single,
            title="Rick and Morty",
            year=2013,
            files=[MediaFile(path=single, size=GB)],
        )
        series = SHOWS / "Rick and Morty (2013)"
        assert _moves(plan) == {single: series / "Season 09" / "Rick and Morty S09E05 - 1080p.mkv"}

    def test_folder_above_the_download_root_is_never_consulted(self):
        # The library path itself ("Shows", "media") is not a release name.
        source = SHOWS / "info"
        with pytest.raises(AppException) as exc:
            plan_rename(
                media_type=MediaType.SHOW,
                media_root=SHOWS,
                release_name="info",
                source=source,
                title="Show",
                year=2019,
                files=_files(source, "info.mkv"),
            )
        assert exc.value.code is ErrorCode.EPISODE_UNPARSEABLE

    def test_two_videos_claiming_one_folder_code_both_stay_extras(self):
        # A pack folder names one episode; two obfuscated videos inside it
        # cannot both be that episode, so neither is placed as it.
        source = SHOWS / "Show.S01E01.1080p-GRP"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E02.mkv", "a.mkv", "b.mkv"),
        )
        series = SHOWS / "Show (2019)"
        assert _moves(plan) == {
            source / "Show.S01E02.mkv": series / "Season 01" / "Show S01E02 - 1080p.mkv",
            source / "a.mkv": series / EXTRAS_DIR / "a.mkv",
            source / "b.mkv": series / EXTRAS_DIR / "b.mkv",
        }
        assert set(plan.extras) == {source / "a.mkv", source / "b.mkv"}

    def test_folder_code_already_taken_by_a_named_video_stays_extra(self):
        # The properly named file owns S01E01; the sample in the same folder
        # must not become a second S01E01.
        source = SHOWS / "Show.S01E01.1080p-GRP"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "Show.S01E01.1080p-GRP.mkv", "Sample/sample.mkv"),
        )
        series = SHOWS / "Show (2019)"
        assert _moves(plan) == {
            source / "Show.S01E01.1080p-GRP.mkv": series / "Season 01" / "Show S01E01 - 1080p.mkv",
            source / "Sample/sample.mkv": series / EXTRAS_DIR / "sample.mkv",
        }

    def test_subtitles_follow_a_folder_named_video(self):
        source = SHOWS / "Show.S01E03-GRP"
        plan = plan_rename(
            media_type=MediaType.SHOW,
            media_root=SHOWS,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=_files(source, "info.mkv", "info.en.srt"),
        )
        season = SHOWS / "Show (2019)" / "Season 01"
        assert _moves(plan) == {
            source / "info.mkv": season / "Show S01E03.mkv",
            source / "info.en.srt": season / "Show S01E03.en.srt",
        }

    def test_fallback_is_logged(self, caplog):
        source = SHOWS / "Show.S01E03-GRP"
        with caplog.at_level("INFO", logger=rename_module.app_logger.name):
            plan_rename(
                media_type=MediaType.SHOW,
                media_root=SHOWS,
                release_name=source.name,
                source=source,
                title="Show",
                year=2019,
                files=_files(source, "info.mkv"),
            )
        assert any(
            "info.mkv" in r.getMessage() and "S01E03" in r.getMessage() for r in caplog.records
        )


class TestPlanMovie:
    def test_largest_video_is_the_main_file_others_are_extras(self):
        source = MOVIES / "Movie.2021.1080p-GRP"
        plan = plan_rename(
            media_type=MediaType.MOVIE,
            media_root=MOVIES,
            release_name=source.name,
            source=source,
            title="Movie",
            year=2021,
            files=[
                MediaFile(path=source / "Movie.2021.1080p-GRP.mkv", size=8 * GB),
                MediaFile(path=source / "Sample" / "sample.mkv", size=50_000_000),
                MediaFile(path=source / "Movie.2021.1080p-GRP.en.srt", size=10),
                MediaFile(path=source / "Movie.2021.1080p-GRP.nfo", size=10),
            ],
        )
        movie_dir = MOVIES / "Movie (2021)"
        assert plan.scan_dir == movie_dir
        assert _moves(plan) == {
            source / "Movie.2021.1080p-GRP.mkv": movie_dir / "Movie (2021) - 1080p.mkv",
            source / "Movie.2021.1080p-GRP.en.srt": movie_dir / "Movie (2021) - 1080p.en.srt",
            source / "Sample" / "sample.mkv": movie_dir / "extras" / "sample.mkv",
        }

    def test_single_file_movie(self):
        single = MOVIES / "Movie.2021.1080p.mkv"
        plan = plan_rename(
            media_type=MediaType.MOVIE,
            media_root=MOVIES,
            release_name=single.name,
            title="Movie",
            year=2021,
            files=[MediaFile(path=single, size=GB)],
        )
        assert _moves(plan) == {single: MOVIES / "Movie (2021)" / "Movie (2021) - 1080p.mkv"}

    def test_no_video_files_plans_nothing_but_still_names_the_scan_dir(self):
        source = MOVIES / "Movie.2021"
        plan = plan_rename(
            media_type=MediaType.MOVIE,
            media_root=MOVIES,
            release_name=source.name,
            source=source,
            title="Movie",
            year=2021,
            files=_files(source, "readme.txt"),
        )
        assert plan.moves == ()
        assert plan.scan_dir == MOVIES / "Movie (2021)"


class TestListFiles:
    def test_recursive_with_sizes(self, tmp_path: Path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "a.mkv").write_bytes(b"12345")
        (tmp_path / "sub" / "b.srt").write_bytes(b"1")
        found = {f.path.relative_to(tmp_path): f.size for f in list_files(tmp_path)}
        assert found == {Path("a.mkv"): 5, Path("sub/b.srt"): 1}

    def test_single_file_and_missing_source(self, tmp_path: Path):
        single = tmp_path / "only.mkv"
        single.write_bytes(b"xyz")
        assert list_files(single) == [MediaFile(path=single, size=3)]
        assert list_files(tmp_path / "nope") == []


class TestApplyPlan:
    def _plan(self, tmp_path: Path) -> RenamePlan:
        source = tmp_path / "Show.S01"
        source.mkdir()
        (source / "Show.S01E01.mkv").write_text("ep1")
        (source / "Show.S01E01.en.srt").write_text("sub")
        (source / "junk.txt").write_text("junk")
        return plan_rename(
            media_type=MediaType.SHOW,
            media_root=tmp_path,
            release_name=source.name,
            source=source,
            title="Show",
            year=2019,
            files=list_files(source),
        )

    def test_moves_files_and_deletes_the_emptied_source(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        apply_plan(plan, tag="job")
        season = tmp_path / "Show (2019)" / "Season 01"
        assert (season / "Show S01E01.mkv").read_text() == "ep1"
        assert (season / "Show S01E01.en.srt").read_text() == "sub"
        assert not plan.source.exists()

    def test_a_file_that_is_already_there_is_never_replaced(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        there = tmp_path / "Show (2019)" / "Season 01" / "Show S01E01.mkv"
        there.parent.mkdir(parents=True)
        there.write_text("someone else's")
        with pytest.raises(RenameIncompleteError, match="already there"):
            apply_plan(plan, tag="job")
        assert there.read_text() == "someone else's"
        there.unlink()
        apply_plan(plan, tag="job")
        assert there.read_text() == "ep1"

    def test_missing_source_file_is_skipped(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        (plan.source / "Show.S01E01.en.srt").unlink()
        apply_plan(plan, tag="job")
        assert (tmp_path / "Show (2019)" / "Season 01" / "Show S01E01.mkv").exists()

    def test_unplanned_video_left_in_source_fails_loudly(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        (plan.source / "unplanned.mkv").write_text("left")
        with pytest.raises(RenameIncompleteError) as exc:
            apply_plan(plan, tag="job")
        assert "unplanned.mkv" in str(exc.value)
        assert (plan.source / "unplanned.mkv").exists()

    def test_rerun_is_a_noop(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        done = apply_plan(plan, tag="job")
        assert apply_plan(plan, tag="job", placed=done) == done
        assert (tmp_path / "Show (2019)" / "Season 01" / "Show S01E01.mkv").read_text() == "ep1"


class TestSourceRootName:
    @pytest.mark.parametrize(
        ("content_path", "expected"),
        [
            ("F:\\Media\\Movies\\Foo (2021) [5.1]", "Foo (2021) [5.1]"),
            ("/media/Shows/Show.S01/", "Show.S01"),
            ("F:\\Media\\Movies\\single.mkv", "single.mkv"),
            ("/media/_incoming/Shows/Show.S01/Show.S01E01.mkv", "Show.S01"),
            ("/media/_incoming/Shows/Show.S01/Season 1/Show.S01E01.mkv", "Show.S01"),
            ("F:\\Media\\_incoming\\Movies\\Foo\\foo.mkv", "Foo"),
            ("/media/_incoming/Movies/single.mkv", "single.mkv"),
            ("/media/_incoming/Movies/Foo/", "Foo"),
        ],
    )
    def test_basename_from_either_separator(self, content_path: str, expected: str):
        from medialab_orchestrator.services.rename import source_root_name

        assert source_root_name(content_path) == expected


class TestInterruptedMove:
    """A move that copied the file but could not remove a locked source."""

    def _plan(self, tmp_path: Path) -> RenamePlan:
        source = tmp_path / "Movie.2021-GRP"
        source.mkdir()
        (source / "Movie.2021-GRP.mkv").write_text("full copy")
        return plan_rename(
            media_type=MediaType.MOVIE,
            media_root=tmp_path,
            release_name=source.name,
            source=source,
            title="Movie",
            year=2021,
            files=list_files(source),
        )

    @pytest.mark.parametrize("copied", ["full copy", "part"])
    def test_a_copy_left_from_before_is_finished(self, tmp_path: Path, copied: str):
        plan = self._plan(tmp_path)
        [copy] = unfinished_copies(plan, "job")
        copy.parent.mkdir(parents=True)
        copy.write_text(copied)
        [dest] = apply_plan(plan, tag="job")
        assert dest.read_text() == "full copy"
        assert not plan.source.exists() and not copy.exists()

    def test_a_whole_copy_without_its_real_name_gets_it(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        [copy] = unfinished_copies(plan, "job")
        copy.parent.mkdir(parents=True)
        plan.moves[0][0].rename(copy)
        assert apply_plan(plan, tag="job") == [plan.moves[0][1]]

    def test_a_finished_plan_leaves_a_new_download_of_the_same_name(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        done = apply_plan(plan, tag="job")
        plan.source.mkdir()
        (plan.source / "another.mkv").write_text("other job")
        assert apply_plan(plan, tag="job", placed=done) == done
        assert (plan.source / "another.mkv").exists()

    def test_a_plan_survives_being_stored(self, tmp_path: Path):
        plan = self._plan(tmp_path)
        assert load_plan(dump_plan(plan)) == plan

    def test_video_left_behind_raises_rename_incomplete(self, tmp_path: Path, monkeypatch):
        plan = self._plan(tmp_path)

        def locked_move(src, dst):
            # Windows: the copy lands, then the locked source cannot be removed.
            shutil.copy2(src, dst)
            raise PermissionError(13, "Permission denied", src)

        monkeypatch.setattr(rename_module.shutil, "move", locked_move)
        with pytest.raises(RenameIncompleteError) as exc:
            apply_plan(plan, tag="job")
        assert "Movie.2021-GRP.mkv" in str(exc.value)
        assert not (tmp_path / "Movie (2021)" / "Movie (2021).mkv").exists()
        assert (plan.source / "Movie.2021-GRP.mkv").exists()


class TestUsableRootName:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("Movie.2021-GRP", "Movie.2021-GRP"),
            ("F:\Media\Movies", None),
            ("/media/Movies", None),
            ("", None),
            ("..", None),
            (None, None),
        ],
    )
    def test_only_a_bare_name_is_usable(self, value, expected):
        from medialab_orchestrator.services.rename import usable_root_name

        assert usable_root_name(value) == expected

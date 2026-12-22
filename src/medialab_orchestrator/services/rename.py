"""Place a finished download into Jellyfin's documented layout.

Movies:  ``Movies/Title (Year) [tmdbid-N]/Title (Year) [tmdbid-N] - 1080p.ext``,
         other videos in ``extras/``.
Shows:   ``Shows/Title (Year) [tmdbid-N]/Season NN/Title SNNEMM - 1080p.ext``, specials in
         ``Season 00``, multi-episode files as ``SNNEMM-EMM``. A video whose
         own name carries no episode takes it from the nearest parent folder
         under the download root that does, then from the release name;
         one video per code. A video with no episode anywhere (a bundled
         movie, a featurette) goes to ``extras/`` under the series folder
         and is reported on the plan. A pack where no video parses at all
         fails the job.

The quality label is what lets Jellyfin show several copies as versions of one
title; a movie recorded in a cinema is labelled CAM whatever its resolution. A
copy never takes the name of another: it goes beside it under a numbered label.

Title, year and id come from TMDB (resolved upstream), never from release names.
PTN parses names for season, episode and quality only. Subtitle and audio files
follow the video whose stem they extend, keeping their language suffix. Everything
else is left in the download folder, which is deleted only once it holds no
video at all.

``plan_rename`` is pure (it takes a file listing and returns moves) so the
placement rules are unit-testable with no disk; ``apply_plan`` does the I/O.
"""

from __future__ import annotations

import contextlib
import itertools
import re
import shutil
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

import PTN
from fastapi import status as fastapi_status
from medialab_contracts import STAGING_SUBDIR, MediaType, ShowNumbering

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger

VIDEO_EXTENSIONS = frozenset({".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm", ".mov"})
SUBTITLE_EXTENSIONS = frozenset(
    {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi"},
)
AUDIO_EXTENSIONS = frozenset(
    {".mka", ".ac3", ".eac3", ".dts", ".aac", ".flac", ".mp3", ".m4a", ".ogg", ".opus"}
)
TRACK_EXTENSIONS = SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS
"""Files Jellyfin plays along with the video whose name they start with."""

CAM_LABEL = "CAM"
_CAM_QUALITIES = frozenset({"Cam", "Telesync", "Telecine", "Screener"})
"""PTN's names for a movie copied before its home release."""
_TMDB_ID_TEMPLATE = " [tmdbid-{tmdb_id}]"
_DISC = re.compile(r"(?i)[ ._-]*\b(?:cd|dvd|disc|disk)[ ._-]?(?P<number>[1-9])\b")
EXTRAS_DIR = "extras"
"""Jellyfin lists videos in this subfolder as extras: not as versions of a
movie, not as episodes of a series."""

MAX_ABSOLUTE_DIGITS = 4
_ABSOLUTE_EPISODE = re.compile(
    rf"\s-\s(?P<absolute>\d{{1,{MAX_ABSOLUTE_DIGITS}}})(?:v\d+)?(?=[\s\[(.]|$)"
)
# A release version after an episode code ("S03E01v2") hides the season from
# PTN; the version says nothing about which episode it is, so it is dropped.
_RELEASE_VERSION = re.compile(r"(?i)\b(S\d+E\d+)v\d+\b")
_SEASON_DIR_TEMPLATE = "Season {season:02d}"
_EPISODE_TEMPLATE = "S{season:02d}E{episode:02d}"
_EPISODE_RANGE_TEMPLATE = "S{season:02d}E{first:02d}-E{last:02d}"
_ILLEGAL_PATH_CHARS = re.compile(r'[\\/:*?"<>|]')
_WHITESPACE = re.compile(r"\s+")


class EpisodeUnparseableError(Exception):
    """Raised when a show's video file name yields no season and episode."""


class RenameIncompleteError(Exception):
    """Raised when video files remain in the source after the moves: a locked
    file kept its original in place, so the job must not report success."""


@dataclass(frozen=True)
class MediaFile:
    path: Path
    size: int


@dataclass(frozen=True)
class RenamePlan:
    source: Path
    scan_dir: Path
    moves: tuple[tuple[Path, Path], ...]
    extras: tuple[Path, ...] = ()
    """Show videos that carried no episode number and were routed to
    ``extras/``; surfaced so the placement is never silent."""


def source_root_name(content_path: str) -> str:
    """The on-disk root name (file or folder) from qBittorrent's content path,
    whichever separator the host used."""
    return content_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def staging_root(media_root: Path) -> Path:
    """Where qBittorrent lands downloads for this library: beside it, never in it."""
    return media_root.parent / STAGING_SUBDIR / media_root.name


def locate_source(media_root: Path, root_name: str) -> Path:
    """The download folder for ``root_name``: under staging, or, for downloads
    that predate the staging directory, under the library root itself."""
    staged = staging_root(media_root) / root_name
    if staged.exists():
        return staged
    legacy = media_root / root_name
    if legacy.exists():
        return legacy
    return staged


def usable_root_name(value: str | None) -> str | None:
    """A job's recorded on-disk root name, or None when it is not a bare name.

    Jobs from before the content_path fix stored a host root path here; joining
    that onto the media root produces nonsense, so anything with a separator or
    a drive is ignored and the caller falls back to the release name.
    """
    if not value or "/" in value or "\\" in value or ":" in value:
        return None
    return value


def sanitize_title(title: str) -> str:
    """Strip characters Windows paths reject, collapse whitespace, drop trailing dots."""
    cleaned = _ILLEGAL_PATH_CHARS.sub("", title)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip()
    return cleaned.rstrip(".").strip()


def title_dir(title: str, year: int, tmdb_id: int = 0) -> str:
    name = sanitize_title(title)
    if year > 0:
        name += f" ({year})"
    if tmdb_id > 0:
        name += _TMDB_ID_TEMPLATE.format(tmdb_id=tmdb_id)
    return name


def quality_label(media_type: MediaType, *names: str) -> str:
    """The version label from the first name that tells: ``CAM`` for a movie
    recorded in a cinema, else the resolution as Jellyfin sorts it, else empty."""
    parsed = [PTN.parse(name) for name in names if name]
    if media_type is MediaType.MOVIE and any(p.get("quality") in _CAM_QUALITIES for p in parsed):
        return CAM_LABEL
    return next((str(p["resolution"]) for p in parsed if p.get("resolution")), "")


IsFree = Callable[[Path, int], bool]
"""Whether a file of this size may be placed at this path."""


def _anywhere(_dest: Path, _size: int) -> bool:
    return True


def free_beside(own: Collection[Path]) -> IsFree:
    """Free on disk: no other video has the name, whatever its extension. The
    job's ``own`` files from an earlier try do not count, nor does the same file."""

    def is_free(dest: Path, size: int) -> bool:
        if not dest.parent.is_dir():
            return True
        same_name = [
            entry
            for entry in dest.parent.iterdir()
            if entry.suffix.lower() in VIDEO_EXTENSIONS
            and entry.stem.casefold() == dest.stem.casefold()
            and entry not in own
        ]
        return all(entry == dest and entry.stat().st_size == size for entry in same_name)

    return is_free


class _Names:
    """Hands out one name per video, numbering a label that is taken."""

    def __init__(self, is_free: IsFree) -> None:
        self._is_free = is_free
        self._given: set[Path] = set()

    def versioned(self, folder: Path, base: str, label: str, video: MediaFile) -> str:
        stem = f"{base} - {label}" if label else base
        return self._first_free(
            folder, video, stem, lambda n: f"{stem} ({n})" if label else f"{base} - Copy {n}"
        )

    def plain(self, folder: Path, video: MediaFile) -> str:
        stem = video.path.stem
        return self._first_free(folder, video, stem, lambda n: f"{stem} ({n})")

    def _first_free(
        self, folder: Path, video: MediaFile, stem: str, numbered: Callable[[int], str]
    ) -> str:
        for candidate in itertools.chain([stem], map(numbered, itertools.count(2))):
            if folder / candidate in self._given:
                continue
            if self._is_free(folder / f"{candidate}{video.path.suffix.lower()}", video.size):
                break
        self._given.add(folder / candidate)
        return candidate


def parse_episode(file_name: str, numbering: ShowNumbering | None = None) -> tuple[int, list[int]]:
    """Canonical season and sorted episode numbers from a file name via PTN.

    With ``numbering``, a release code (``S03E01``) maps to its canonical
    episode and a fansub name with no season (``Title - 48 (1080p)``) maps by
    its absolute number. Raises ``EpisodeUnparseableError`` when nothing
    parses, so the caller can fail the whole job instead of half-placing a
    season.
    """
    parsed = PTN.parse(_RELEASE_VERSION.sub(r"\1", file_name))
    season = parsed.get("season")
    episode = parsed.get("episode")
    if numbering is not None and numbering.is_mapped and season is None:
        absolute = parse_absolute_episode(file_name)
        number = numbering.for_absolute(absolute) if absolute is not None else None
        if number is not None:
            return number.season, [number.episode]
    if isinstance(season, list) or not isinstance(season, int):
        raise EpisodeUnparseableError(f"No single season number in file name: {file_name!r}")
    episodes = episode if isinstance(episode, list) else [episode]
    if not episodes or not all(isinstance(e, int) for e in episodes):
        raise EpisodeUnparseableError(f"No episode number in file name: {file_name!r}")
    if numbering is not None:
        return _to_canonical(numbering, season, sorted(episodes))
    return season, sorted(episodes)


def parse_absolute_episode(name: str) -> int | None:
    """The absolute number of a fansub-style name, or None. Mirrors the
    downloader's parser (``services/numbering.py`` there); PTN reads these
    names wrong, taking digits from the trailing CRC."""
    match = _ABSOLUTE_EPISODE.search(name)
    return int(match.group("absolute")) if match else None


def _to_canonical(
    numbering: ShowNumbering, season: int, episodes: list[int]
) -> tuple[int, list[int]]:
    """A release code -> canonical when every episode maps into one canonical
    season. For a mapped show a code is read as a release code first (that is
    how releases are named), then as a canonical one; a code that is neither
    raises, so the file goes to extras instead of an invented season."""
    if not numbering.is_mapped:
        return season, episodes
    numbers = [numbering.for_release(season, e) for e in episodes]
    mapped = [n for n in numbers if n is not None]
    if len(mapped) == len(numbers) and len({n.season for n in mapped}) == 1:
        return mapped[0].season, sorted(n.episode for n in mapped)
    if all(numbering.for_canonical(season, e) is not None for e in episodes):
        return season, episodes
    raise EpisodeUnparseableError(
        f"S{season:02d}E{episodes[0]:02d} is neither a release nor a TMDB episode of this show"
    )


EpisodeCode = tuple[int, tuple[int, ...]]
"""``(season, episodes)`` as a hashable key: the identity of one placed file."""


def _fallback_names(video: Path, source: Path, release_name: str) -> list[str]:
    """Where an episode code may come from when the file name has none: each
    parent folder from the file up to the download root, then the release
    name. Nothing above the root is a release name."""
    names: list[str] = []
    for parent in video.parents:
        if parent == source.parent or parent == parent.parent:
            break
        names.append(parent.name)
    names.append(release_name)
    return names


def _episode_from_fallback(
    video: Path, source: Path, release_name: str, numbering: ShowNumbering | None
) -> tuple[EpisodeCode, str] | None:
    """The first fallback name that parses, with the code it yields."""
    for name in _fallback_names(video, source, release_name):
        try:
            season, episodes = parse_episode(name, numbering)
        except EpisodeUnparseableError:
            continue
        return (season, tuple(episodes)), name
    return None


def episode_stem(title: str, season: int, episodes: Sequence[int]) -> str:
    clean = sanitize_title(title)
    if len(episodes) == 1:
        return f"{clean} {_EPISODE_TEMPLATE.format(season=season, episode=episodes[0])}"
    tag = _EPISODE_RANGE_TEMPLATE.format(season=season, first=episodes[0], last=episodes[-1])
    return f"{clean} {tag}"


def list_files(source: Path) -> list[MediaFile]:
    """Every file under ``source`` (or ``source`` itself when it is a file), with sizes."""
    if source.is_file():
        return [MediaFile(path=source, size=source.stat().st_size)]
    if not source.is_dir():
        return []
    return sorted(
        (MediaFile(path=p, size=p.stat().st_size) for p in source.rglob("*") if p.is_file()),
        key=lambda f: str(f.path),
    )


def _is_video(file: MediaFile) -> bool:
    return file.path.suffix.lower() in VIDEO_EXTENSIONS


def _companions(video: MediaFile, files: Sequence[MediaFile]) -> list[tuple[MediaFile, str]]:
    """Subtitle and audio files whose stem extends the video's stem, with the extra suffix
    (``.en``, ``.forced``) they carry after it."""
    stem = video.path.stem
    found = []
    for f in files:
        if f.path.suffix.lower() not in TRACK_EXTENSIONS or f.path.parent != video.path.parent:
            continue
        if f.path.stem == stem or f.path.stem.startswith(stem + "."):
            found.append((f, f.path.stem[len(stem) :]))
    return found


def _resolve_episodes(
    videos: Sequence[MediaFile],
    source: Path,
    release_name: str,
    numbering: ShowNumbering | None,
) -> tuple[dict[Path, EpisodeCode], list[str]]:
    """Each video's episode code: from its own name, else from a parent folder
    or the release name when no other video claims that code. Videos left
    out are extras; the reasons say why."""
    codes: dict[Path, EpisodeCode] = {}
    reasons: list[str] = []
    fallbacks: dict[Path, tuple[EpisodeCode, str]] = {}
    for video in videos:
        try:
            season, episodes = parse_episode(video.path.name, numbering)
        except EpisodeUnparseableError as exc:
            found = _episode_from_fallback(video.path, source, release_name, numbering)
            if found is None:
                reasons.append(str(exc))
            else:
                fallbacks[video.path] = found
            continue
        codes[video.path] = (season, tuple(episodes))
    claimed = set(codes.values())
    wanted = [code for code, _ in fallbacks.values()]
    for path, (code, origin) in fallbacks.items():
        if code in claimed or wanted.count(code) > 1:
            reasons.append(f"Folder-derived episode already taken for {path.name!r}")
            continue
        codes[path] = code
        app_logger.info(
            "Episode %s for %r taken from %r (file name carries none)",
            _EPISODE_TEMPLATE.format(season=code[0], episode=code[1][0]),
            path.name,
            origin,
        )
    return codes, reasons


def _plan_show(
    *,
    series_dir: Path,
    names: _Names,
    title: str,
    files: Sequence[MediaFile],
    source: Path,
    release_name: str,
    numbering: ShowNumbering | None = None,
) -> tuple[Path, list[tuple[Path, Path]], list[Path]]:
    """Episodes into season folders; videos with no episode number into
    ``extras/``. Raises only when nothing parses: that is a badly named pack,
    not a pack with extras."""
    moves: list[tuple[Path, Path]] = []
    extras: list[Path] = []
    videos = list(filter(_is_video, files))
    codes, reasons = _resolve_episodes(videos, source, release_name, numbering)
    for video in videos:
        code = codes.get(video.path)
        if code is None:
            extras.append(video.path)
            name = names.plain(series_dir / EXTRAS_DIR, video)
            moves.append((video.path, series_dir / EXTRAS_DIR / f"{name}{video.path.suffix}"))
            continue
        season, episodes = code
        season_dir = series_dir / _SEASON_DIR_TEMPLATE.format(season=season)
        label = quality_label(MediaType.SHOW, video.path.stem, release_name)
        stem = names.versioned(season_dir, episode_stem(title, season, episodes), label, video)
        moves.append((video.path, season_dir / f"{stem}{video.path.suffix.lower()}"))
        for companion, extra in _companions(video, files):
            moves.append((companion.path, season_dir / f"{stem}{extra}{companion.path.suffix}"))
    if extras and len(extras) == len(moves):
        raise AppException(
            status_code=fastapi_status.HTTP_422_UNPROCESSABLE_CONTENT,
            code=ErrorCode.EPISODE_UNPARSEABLE,
            detail="No episode parsed from any video file. " + "; ".join(reasons),
        )
    return series_dir, moves, extras


def _disc_set(main: MediaFile, videos: Sequence[MediaFile]) -> list[tuple[MediaFile, str]]:
    """The files of a movie split over discs, in order, with Jellyfin's suffix.
    Just the main video when it is whole."""

    def split(video: MediaFile) -> tuple[str, str] | None:
        found = _DISC.search(video.path.stem)
        if found is None:
            return None
        return _DISC.sub("", video.path.stem, count=1).casefold(), found["number"]

    own = split(main)
    if own is None:
        return [(main, "")]
    discs = {part[1]: v for v in videos if (part := split(v)) is not None and part[0] == own[0]}
    if len(discs) == 1:
        return [(main, "")]
    return [(discs[number], f"-cd{number}") for number in sorted(discs)]


def _plan_movie(
    *, movie_dir: Path, names: _Names, release_name: str, files: Sequence[MediaFile]
) -> tuple[Path, list[tuple[Path, Path]]]:
    videos = sorted(filter(_is_video, files), key=lambda f: f.size, reverse=True)
    if not videos:
        return movie_dir, []
    main = videos[0]
    discs = _disc_set(main, videos)
    label = quality_label(MediaType.MOVIE, main.path.stem, release_name)
    stem = names.versioned(movie_dir, movie_dir.name, label, main)
    moves: list[tuple[Path, Path]] = []
    for video, disc in discs:
        moves.append((video.path, movie_dir / f"{stem}{disc}{video.path.suffix.lower()}"))
        for companion, extra in _companions(video, files):
            moves.append(
                (companion.path, movie_dir / f"{stem}{disc}{extra}{companion.path.suffix}")
            )
    placed = {video.path for video, _ in discs}
    for video in videos:
        if video.path not in placed:
            name = names.plain(movie_dir / EXTRAS_DIR, video)
            moves.append((video.path, movie_dir / EXTRAS_DIR / f"{name}{video.path.suffix}"))
    return movie_dir, moves


def plan_rename(
    *,
    media_type: MediaType,
    media_root: Path,
    release_name: str,
    title: str,
    year: int,
    files: Sequence[MediaFile],
    source: Path | None = None,
    numbering: ShowNumbering | None = None,
    tmdb_id: int = 0,
    folder: Path | None = None,
    is_free: IsFree = _anywhere,
) -> RenamePlan:
    """Compute every file move for a download without touching the filesystem.

    ``source`` defaults to the download folder under staging; the worker passes
    the located folder (staging, or the library root for legacy downloads).
    ``numbering`` maps a show's release codes and absolute numbers to canonical.
    ``folder`` is the one the title already has; ``is_free`` knows the disk.
    """
    source = source if source is not None else staging_root(media_root) / release_name
    extras: list[Path] = []
    title_folder = folder or media_root / title_dir(title, year, tmdb_id)
    names = _Names(is_free)
    if media_type is MediaType.MOVIE:
        scan_dir, moves = _plan_movie(
            movie_dir=title_folder, names=names, release_name=release_name, files=files
        )
    else:
        scan_dir, moves, extras = _plan_show(
            series_dir=title_folder,
            names=names,
            title=title,
            files=files,
            source=source,
            release_name=release_name,
            numbering=numbering,
        )
    return RenamePlan(source=source, scan_dir=scan_dir, moves=tuple(moves), extras=tuple(extras))


def apply_plan(plan: RenamePlan) -> list[Path]:
    """Execute the moves and return every destination that now exists.

    Idempotent: existing destinations and missing sources are skipped, so a
    retry after a partial run finishes the remainder. The source folder is
    removed only once it holds no video file. The returned list is what a later
    delete removes, exactly.
    """
    for src, dest in plan.moves:
        if not src.exists():
            continue
        if dest.exists():
            # An interrupted move: the copy landed but the locked source stayed.
            # Same size means the copy is complete, so only the source goes;
            # otherwise the destination is a partial copy and is redone.
            if dest.stat().st_size == src.stat().st_size:
                _unlink_quietly(src)
                continue
            dest.unlink()
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(src), str(dest))
        except PermissionError:
            # Windows: the copy may have landed while the source is locked (a
            # scanner or Jellyfin reading it). Leave both; the check below fails
            # the job so a retry finishes it once the lock clears.
            continue
    leftover = (
        [f.path.name for f in list_files(plan.source) if _is_video(f)]
        if plan.source.is_dir()
        else []
    )
    if leftover:
        raise RenameIncompleteError(
            "Video still present in the download folder after the move (locked?): "
            + ", ".join(leftover)
        )
    if plan.source.is_dir():
        shutil.rmtree(plan.source)
    return [dest for _, dest in plan.moves if dest.exists()]


def _unlink_quietly(path: Path) -> None:
    # A still-locked source is reported by the leftover check in apply_plan.
    with contextlib.suppress(PermissionError):
        path.unlink()

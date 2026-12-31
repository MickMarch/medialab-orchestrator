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
import json
import re
import shutil
from collections.abc import Callable, Collection, Container, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import PTN
from fastapi import status as fastapi_status
from medialab_contracts import MEDIA_TYPE_SUBDIRS, STAGING_SUBDIR, MediaType, ShowNumbering

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger

VIDEO_EXTENSIONS = frozenset({".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm", ".mov"})
ANY_VIDEO_EXTENSIONS = VIDEO_EXTENSIONS | {
    *(".wmv", ".mpg", ".mpeg", ".m2ts", ".mts", ".vob", ".iso", ".img", ".flv", ".f4v"),
    *(".divx", ".ogv", ".ogm", ".3gp", ".asf", ".rm", ".rmvb", ".strm", ".wtv", ".m2v"),
}
"""Wider than what is placed: a video this does not know would not be protected."""
SUBTITLE_EXTENSIONS = frozenset(
    {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi"},
)
AUDIO_EXTENSIONS = frozenset(
    {".mka", ".ac3", ".eac3", ".dts", ".aac", ".flac", ".mp3", ".m4a", ".ogg", ".opus"}
)
TRACK_EXTENSIONS = SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS
"""Files Jellyfin plays along with the video whose name they start with."""

CAM_LABEL = "CAM"
_UHD_LABELS = {"4K": "2160p", "8K": "4320p"}
"""Jellyfin sorts versions by labels that end in ``p`` or ``i`` only."""
_YEAR = re.compile(r"(?<=.)\b(?:19|20)\d\d\b")
_ENDS_IN_YEAR = re.compile(r"(?<=.)\b(?:19|20)\d\d\W*$")
_CAM = re.compile(
    r"(?i)\b(?:(?:hd|hq)[ ._-]?cam(?:[ ._-]?rip)?|cam[ ._-]?rip|hd[ ._-]?t[sc](?:[ ._-]?rip)?"
    r"|dcp[ ._-]?rip|telesync|(?:dvd|web)[ ._-]?scr(?:eener)?|pre[ ._-]?dvd(?:[ ._-]?rip)?"
    r"|pdvd(?:[ ._-]?rip)?)\b"
)
_CAM_WORD = re.compile(r"(?i)\b(?:cam|screener|telecine)\b")
"""Also words in titles, so they count only after a year."""
_CAM_SHORT = re.compile(r"(?i)\b(?:ts(?:[ ._-]?rip)?|tc|scr)\b")
"""Short enough to be a release group or a tag as well."""
_HOME_SOURCE = re.compile(
    r"(?i)\b(?:blu[ ._-]?ray|(?:bd|br|dvd|web)[ ._-]?rip|web[ ._-]?dl|(?:bd)?remux|hdtv|uhd|dvd[59]"
    r"|amzn|nf|dsnp|hmax|atvp|hulu)\b"
)
_NOT_SHORT = re.compile(r"(?i)\b(?:web|hdr(?:10)?|hd[ ._-]?rip|theatrical)\b")
"""Beside these the short tags mean something else."""
_RELEASE_GROUP = re.compile(r"-\s*\w+(?:\s*\[[^\]]*\])?\s*$")
_UNFINISHED_PREFIX = ".medialab-"
_UNFINISHED_TEMPLATE = _UNFINISHED_PREFIX + "{tag}-{index}.part"
_TMDB_ID_TEMPLATE = " [tmdbid-{tmdb_id}]"
_DISC_SUFFIX = re.compile(r"(?i)-cd\d\b")
_DISC = re.compile(r"(?i)[ ._-]*\b(?:cd|dvd|disc|disk)[ ._-]?(?P<number>[1-9])\b")
DISC_FOLDERS = frozenset({"video_ts", "bdmv"})
EXTRAS_DIR = "extras"
"""Jellyfin lists videos in this subfolder as extras: not as versions of a
movie, not as episodes of a series."""

_RELATIVE_NAMES = frozenset({".", ".."})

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


_PLACED_EPISODES = re.compile(r"\bS(\d+)E(\d+)(?:-E(\d+))?(?!.*\bS\d+E\d)")
"""The episodes a file in the library is named for; the last one, after the title."""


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


def placed_episodes(paths: Iterable[str]) -> set[tuple[int, int]]:
    """The episodes that files placed in the library are named for."""
    placed: set[tuple[int, int]] = set()
    for path in paths:
        if match := _PLACED_EPISODES.search(PurePosixPath(path).name):
            season, first = int(match[1]), int(match[2])
            placed |= {(season, n) for n in range(first, int(match[3] or first) + 1)}
    return placed


def source_root_name(content_path: str) -> str:
    """The on-disk root name (file or folder) from qBittorrent's content path,
    whichever separator the host used. The content path of a torrent with a single
    file in a folder is that file, so the name is taken from right below the
    staging folder of the library when the path goes through it."""
    parts = content_path.replace("\\", "/").rstrip("/").split("/")
    if STAGING_SUBDIR in parts:
        below = parts[parts.index(STAGING_SUBDIR) + 1 :][1:]
        if below:
            return below[0]
    return parts[-1]


def roots_in_use(
    transfers: dict[str, Any] | None, media_type: MediaType, *, but: str | None
) -> set[str]:
    """The names right below the staging folder that torrents still in qBittorrent
    write to, without the torrent ``but``. Two torrents can share one folder."""
    library = f"/{STAGING_SUBDIR}/{MEDIA_TYPE_SUBDIRS[media_type]}/"
    paths = (
        str(transfer.get("content_path") or "").replace("\\", "/")
        for transfer in (transfers or {}).get("data", [])
        if str(transfer.get("hash", "")).lower() != (but or "").lower()
    )
    return {source_root_name(path) for path in paths if library in path}


def folder_around(name: str, staging: Path, *, taken: Container[str] = ()) -> str | None:
    """The one download folder that holds a file of this name, for a job that has
    the file on record instead of the folder. None when it is not certain, or when
    the folder is ``taken`` by another download."""
    if usable_root_name(name) is None or not staging.is_dir():
        return None
    found = [d.name for d in staging.iterdir() if d.is_dir() and (d / name).is_file()]
    return found[0] if len(found) == 1 and found[0] not in taken else None


def staging_root(media_root: Path) -> Path:
    """Where qBittorrent lands downloads for this library: beside it, never in it."""
    return media_root.parent / STAGING_SUBDIR / media_root.name


def usable_root_name(value: str | None) -> str | None:
    """A job's recorded on-disk root name, or None when it is not a bare name.

    Jobs from before the content_path fix stored a host root path here; joining
    that onto the media root produces nonsense, so anything with a separator or
    a drive is ignored and the caller falls back to the release name.
    """
    if not value or value in _RELATIVE_NAMES or "/" in value or "\\" in value or ":" in value:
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


def _is_cam(names: Sequence[str], *, certain: bool = False) -> bool:
    """Whether a release says it was copied before the home release. Unsure means
    no, since cams get replaced: one name with a home source settles it, the
    title before the year does not count, nor does a release group. ``certain``
    leaves out the tags that can mean something else, such as TC."""
    if any(_HOME_SOURCE.search(name) for name in names):
        return False
    after_year = [name[years[-1].end() :] for name in names if (years := [*_YEAR.finditer(name)])]
    said = after_year or names
    if any(_CAM.search(text) for text in said) or any(map(_CAM_WORD.search, after_year)):
        return True
    return (
        not certain
        and not any(_NOT_SHORT.search(name) for name in names)
        and any(_CAM_SHORT.search(_RELEASE_GROUP.sub("", text)) for text in said)
    )


def _without_extension(name: str) -> str:
    """``.ts`` is a video extension, but straight after the year it can only be
    how a telesync is named."""
    stem, dot, extension = name.rpartition(".")
    if extension == "TS" and _ENDS_IN_YEAR.search(stem):
        return name
    return stem if dot and f".{extension.lower()}" in ANY_VIDEO_EXTENSIONS else name


def is_certainly_cam(name: str) -> bool:
    return _is_cam([_without_extension(name)], certain=True)


def quality_label(media_type: MediaType, *files: str) -> str:
    """The version label from the first name that tells: ``CAM`` for a movie
    recorded in a cinema, else the resolution as Jellyfin sorts it, else empty."""
    names = [_without_extension(name) for name in files if name]
    if media_type is MediaType.MOVIE and _is_cam(names):
        return CAM_LABEL
    found = (PTN.parse(name).get("resolution") for name in names)
    label = next((str(resolution) for resolution in found if resolution), "")
    return _UHD_LABELS.get(label, label)


def is_unplaceable(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in ANY_VIDEO_EXTENSIONS and suffix not in VIDEO_EXTENSIONS


def is_unfinished(path: Path) -> bool:
    """A file on its way in, possibly the only copy of it."""
    return path.name.startswith(_UNFINISHED_PREFIX)


IsFree = Callable[[Path, str], bool]
"""Whether no video in this folder has this name, and no track belongs to it."""


def _anywhere(_folder: Path, _stem: str) -> bool:
    return True


def _has_name(file_name: str, stem: str) -> bool:
    name, own = file_name.casefold(), stem.casefold()
    rest = name.removeprefix(own)
    return name.startswith(own) and (rest[:1] in ("", ".") or bool(_DISC_SUFFIX.match(rest)))


def free_beside(reserved: Collection[Path]) -> IsFree:
    """Free on disk, and not promised to another job in ``reserved``. A subtitle
    or audio file left alone counts too: a new video would take it over."""
    blocking = ANY_VIDEO_EXTENSIONS | TRACK_EXTENSIONS

    def is_free(folder: Path, stem: str) -> bool:
        there = [path.name for path in reserved if path.parent == folder]
        if folder.is_dir():
            there += [e.name for e in folder.iterdir() if e.suffix.lower() in blocking]
        return not any(_has_name(name, stem) for name in there)

    return is_free


class VersionNames:
    """Hands out one name per video, numbering a label that is taken."""

    def __init__(self, is_free: IsFree = _anywhere) -> None:
        self._is_free = is_free
        self._given: set[tuple[Path, str]] = set()

    def versioned(self, folder: Path, base: str, label: str) -> str:
        if not label:
            return self._first_free(folder, base, lambda n: f"{base} - Copy {n}")
        return self.plain(folder, f"{base} - {label}")

    def plain(self, folder: Path, stem: str) -> str:
        return self._first_free(folder, stem, lambda n: f"{stem} ({n})")

    def _first_free(self, folder: Path, stem: str, numbered: Callable[[int], str]) -> str:
        names = itertools.chain([stem], map(numbered, itertools.count(2)))
        name = next(
            n
            for n in names
            if (folder, n.casefold()) not in self._given and self._is_free(folder, n)
        )
        self._given.add((folder, name.casefold()))
        return name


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


def season_dir(season: int) -> str:
    return _SEASON_DIR_TEMPLATE.format(season=season)


def is_disc_part(stem: str) -> bool:
    return _DISC.search(stem) is not None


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
    names: VersionNames,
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
            name = names.plain(series_dir / EXTRAS_DIR, video.path.stem)
            moves.append((video.path, series_dir / EXTRAS_DIR / f"{name}{video.path.suffix}"))
            continue
        season, episodes = code
        folder = series_dir / season_dir(season)
        label = quality_label(MediaType.SHOW, video.path.stem, release_name)
        stem = names.versioned(folder, episode_stem(title, season, episodes), label)
        moves.append((video.path, folder / f"{stem}{video.path.suffix.lower()}"))
        for companion, extra in _companions(video, files):
            moves.append((companion.path, folder / f"{stem}{extra}{companion.path.suffix}"))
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
    discs: dict[str, MediaFile] = {}
    for video in videos:  # largest first, so a sample of a disc does not replace it
        part = split(video)
        if part is not None and part[0] == own[0]:
            discs.setdefault(part[1], video)
    if len(discs) == 1:
        return [(main, "")]
    return [(discs[number], f"-cd{number}") for number in sorted(discs)]


def _plan_movie(
    *, movie_dir: Path, names: VersionNames, release_name: str, files: Sequence[MediaFile]
) -> tuple[Path, list[tuple[Path, Path]]]:
    videos = sorted(filter(_is_video, files), key=lambda f: f.size, reverse=True)
    if not videos:
        return movie_dir, []
    main = videos[0]
    discs = _disc_set(main, videos)
    label = quality_label(MediaType.MOVIE, main.path.stem, release_name)
    stem = names.versioned(movie_dir, movie_dir.name, label)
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
            name = names.plain(movie_dir / EXTRAS_DIR, video.path.stem)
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
    names = VersionNames(is_free)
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


def dump_plan(plan: RenamePlan) -> str:
    return json.dumps(
        {
            "source": str(plan.source),
            "scan_dir": str(plan.scan_dir),
            "moves": [[str(src), str(dest)] for src, dest in plan.moves],
            "extras": [str(path) for path in plan.extras],
        }
    )


def load_plan(text: str) -> RenamePlan:
    raw = json.loads(text)
    return RenamePlan(
        source=Path(raw["source"]),
        scan_dir=Path(raw["scan_dir"]),
        moves=tuple((Path(src), Path(dest)) for src, dest in raw["moves"]),
        extras=tuple(Path(path) for path in raw["extras"]),
    )


def unfinished_copies(plan: RenamePlan, tag: str) -> list[Path]:
    """Where each move keeps its file until it is whole, in the order of the moves.
    Jellyfin skips the name, and no other job uses it."""
    return [
        dest.parent / _UNFINISHED_TEMPLATE.format(tag=tag, index=index)
        for index, (_, dest) in enumerate(plan.moves)
    ]


def video_count(plan: RenamePlan) -> int:
    return sum(src.suffix.lower() in VIDEO_EXTENSIONS for src, _ in plan.moves)


def is_started(plan: RenamePlan, tag: str, placed: Collection[Path]) -> bool:
    """Whether applying the plan has moved anything; until then it may be redone."""
    return bool(placed) or any(copy.exists() for copy in unfinished_copies(plan, tag))


def apply_plan(
    plan: RenamePlan,
    *,
    tag: str,
    placed: Collection[Path] = (),
    record: Callable[[Path], None] = lambda _path: None,
) -> list[Path]:
    """Execute the moves and return every destination this plan has placed.

    Each file arrives under a name of its own and gets its real one only when
    it is whole and that name is free, so nothing that is already there is ever
    replaced. ``record`` is told just before, and ``placed`` is what it was told
    in earlier tries; no other file is taken for the plan's own. The same plan
    can be applied again after any interruption; it has to be the same, since
    what is left of a download would plan differently. The source folder goes
    only once every file is placed and no video is left.
    """
    done: list[Path] = []
    locked: list[str] = []
    moved = False
    copies = unfinished_copies(plan, tag)
    lost = [
        src.name
        for (src, dest), copy in zip(plan.moves, copies, strict=True)
        if src.suffix.lower() in VIDEO_EXTENSIONS
        # One that was placed and is gone since was removed on purpose.
        and not (src.exists() or copy.exists() or dest in placed)
    ]
    if lost:
        raise RenameIncompleteError("Missing from the download folder: " + ", ".join(lost))
    for (src, dest), copy in zip(plan.moves, copies, strict=True):
        if dest in placed and not copy.exists():
            # Placed earlier, and maybe removed since. Whatever is in the download
            # folder now belongs to another job.
            if dest.exists():
                done.append(dest)
            continue
        if not src.exists() and not copy.exists():
            continue
        if dest.exists():
            raise RenameIncompleteError(
                f"{dest.name} is already there and is not from this download. "
                "Rename or remove it, then try again."
            )
        if not _arrived(src, copy):
            locked.append(src.name)
            continue
        record(dest)
        copy.rename(dest)
        done.append(dest)
        moved = True
    if not moved and not locked:
        # Finished earlier; the download folder may be another job's by now.
        return done
    if plan.source.is_dir():
        planned = {src for src, _ in plan.moves}
        locked += [
            f.path.name
            for f in list_files(plan.source)
            if f.path not in planned and f.path.suffix.lower() in ANY_VIDEO_EXTENSIONS
        ]
    if locked:
        raise RenameIncompleteError(
            "Files still in the download folder after the move (locked?): " + ", ".join(locked)
        )
    if plan.source.is_dir():
        shutil.rmtree(plan.source)
    return done


def _arrived(src: Path, copy: Path) -> bool:
    """Bring ``src`` to ``copy`` and say whether it is whole and ``src`` is gone."""
    if not src.exists():
        return True
    if copy.exists() and copy.stat().st_size != src.stat().st_size:
        copy.unlink()
    if copy.exists():
        _unlink_quietly(src)
    else:
        copy.parent.mkdir(parents=True, exist_ok=True)
        # Windows: the copy may land while the source is locked (a scanner or
        # Jellyfin reading it). A retry finishes it once the lock clears.
        with contextlib.suppress(PermissionError):
            shutil.move(str(src), str(copy))
    return not src.exists()


def _unlink_quietly(path: Path) -> None:
    with contextlib.suppress(PermissionError):
        path.unlink()

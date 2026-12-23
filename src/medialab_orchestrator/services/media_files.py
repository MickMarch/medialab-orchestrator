"""Which files on disk belong together: what is a video, what goes with it, and
what can be removed along with it."""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from medialab_contracts import MEDIA_TYPE_SUBDIRS, MediaType

from medialab_orchestrator.core.config import config
from medialab_orchestrator.services.rename import (
    ANY_VIDEO_EXTENSIONS,
    AUDIO_EXTENSIONS,
    TRACK_EXTENSIONS,
    is_unfinished,
)

_COMPANION_SEPARATORS = (".", "-")
PREVIEW_IMAGES_SUFFIX = ".trickplay"
COMPANION_EXTENSIONS = TRACK_EXTENSIONS | frozenset(
    {
        *(".nfo", ".xml", ".txt", ".jpg", ".jpeg", ".png", ".webp", ".tbn", ".bif"),
    }
)

TEXT_EXTENSIONS = frozenset({".txt", ".url", ".htm", ".html"})
PROGRAM_EXTENSIONS = frozenset({".exe", ".scr", ".bat", ".cmd", ".msi", ".lnk"})
CHECKSUM_EXTENSIONS = frozenset({".sfv", ".md5", ".srr"})
WORTHLESS_ALONE = (
    (COMPANION_EXTENSIONS - AUDIO_EXTENSIONS)
    | TEXT_EXTENSIONS
    | PROGRAM_EXTENSIONS
    | CHECKSUM_EXTENSIONS
)
"""Of no use without a video. Music is."""


@dataclass(frozen=True)
class Contents:
    folder: Path
    files: list[Path]
    folders: list[Path]
    has_links: bool


def contents_of(folder: Path) -> Contents:
    """Raises when a part cannot be read: it could hold the video."""

    def unreadable(error: OSError) -> None:
        raise error

    files, folders, has_links = [], [folder], False
    for parent, below, names in os.walk(folder, onerror=unreadable):
        for name in below:
            path = Path(parent, name)
            has_links |= path.is_symlink()
            folders.append(path)
        for name in names:
            path = Path(parent, name)
            if path.is_symlink():
                has_links = True
            else:
                files.append(path)
    return Contents(folder, files, folders, has_links)


def media_root(media_type: MediaType) -> Path:
    return Path(config.media_mount_path) / MEDIA_TYPE_SUBDIRS[media_type]


# A path below a media type's folder with case and Unicode form ignored: the
# host does not tell them apart, and Jellyfin may spell a name either way.
PathKey = tuple[str, ...]


def fold(part: str) -> str:
    return unicodedata.normalize("NFC", part).casefold()


def path_key(parts: Iterable[str]) -> PathKey:
    return tuple(fold(part) for part in parts)


def is_video(path: Path) -> bool:
    return path.suffix.lower() in ANY_VIDEO_EXTENSIONS or is_unfinished(path)


def covers(folder: PathKey, path: PathKey) -> bool:
    return path[: len(folder)] == folder


def folders_down_to(file: Path, root: Path) -> list[Path]:
    """Every folder between the root and the file, outermost first. A title
    that is itself a folder (a disc rip) counts as one."""
    folders = [parent for parent in file.parents if root in parent.parents]
    return [*reversed(folders), *([file] if file.is_dir() else [])]


def _is_companion(entry: Path) -> bool:
    if entry.is_dir():
        return entry.suffix == PREVIEW_IMAGES_SUFFIX
    return entry.suffix.lower() in COMPANION_EXTENSIONS


def companions(video: Path, selected: set[Path]) -> list[Path]:
    """The files next to a video that carry its name: subtitles, images, metadata.
    One whose name also starts with another video's longer name is that one's,
    and all stay for a video of the same name that is not selected."""
    entries = list(video.parent.iterdir())
    own = fold(video.stem)
    neighbours = [e for e in entries if is_video(e) and e not in selected]
    if any(fold(e.stem) == own for e in neighbours):
        return []
    stems = {fold(e.stem) for e in entries if is_video(e)} | {own}

    def owner(name: str) -> str | None:
        owners = [s for s in stems if name.startswith(tuple(s + c for c in _COMPANION_SEPARATORS))]
        return max(owners, key=len, default=None)

    return [e for e in entries if _is_companion(e) and owner(fold(e.name)) == own]


def holds_only(folder: Path, going: set[Path]) -> bool:
    """Nothing would be missed besides what goes anyway. An archive or music
    next to a video would be, and so would what cannot be read."""
    try:
        contents = contents_of(folder)
    except OSError:
        return False
    return not contents.has_links and all(
        not going.isdisjoint([file, *file.parents])
        or (file.suffix.lower() in WORTHLESS_ALONE and not is_video(file))
        for file in contents.files
    )


def removal_targets(
    videos: list[Path],
    *,
    root: Path,
    kept: set[PathKey],
    only_known_videos: bool,
    spare_others: bool = False,
) -> list[Path]:
    """What to remove for these videos: the outermost folder that holds nothing
    else, or the video and its companions. ``only_known_videos`` also keeps a
    folder that has a video on disk which is not in the selection, and
    ``spare_others`` one with anything of use, when nobody was shown the list."""

    def key(path: Path) -> PathKey:
        return path_key(path.relative_to(root).parts)

    def keeps_nothing(path: Path) -> bool:
        return not any(covers(key(path), other) for other in kept)

    targets: list[Path] = []
    selected = set(videos)
    going = selected | {c for video in videos for c in companions(video, selected)}
    for video in videos:
        if any(covers(key(target), key(video)) for target in targets):
            continue
        folder = next(
            (
                f
                for f in folders_down_to(video, root)
                if keeps_nothing(f)
                and not any(is_unfinished(p) for p in f.rglob("*"))
                and not (only_known_videos and other_videos(f, selected))
                and (not spare_others or holds_only(f, going))
            ),
            None,
        )
        if folder is not None:
            targets.append(folder)
        else:
            targets += [video, *(c for c in companions(video, selected) if keeps_nothing(c))]
    return list(dict.fromkeys(targets))


def leads_outside(target: Path, root: Path) -> bool:
    real_root = root.resolve()
    return target.resolve() != real_root / target.relative_to(root)


def other_videos(folder: Path, selected: set[Path]) -> bool:
    return any(is_video(path) and path not in selected for path in folder.rglob("*"))


def listing(targets: list[Path], root: Path) -> tuple[list[str], int]:
    """Every file, with a folder of preview images as one entry, and the size of all."""
    names: set[str] = set()
    size = 0
    for target in targets:
        for path in [target] if target.is_file() else target.rglob("*"):
            if not path.is_file():
                continue
            size += path.stat().st_size
            previews = next((p for p in path.parents if p.suffix == PREVIEW_IMAGES_SUFFIX), path)
            names.add(previews.relative_to(root).as_posix())
    return sorted(names), size


def within_any(path: Path, targets: list[Path]) -> bool:
    return any(path == target or target in path.parents for target in targets)

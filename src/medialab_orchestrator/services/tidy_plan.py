"""What it takes to give titles that are already in the library the names Jellyfin
documents, the same ones ``rename.py`` gives a download. Reads the disk, changes
nothing.

A folder's entries are moved one by one, and a folder that holds no video of the
title goes in one piece. Whatever belongs to a video by name (subtitles,
pictures, trickplay) follows it; the rest keeps its name in the new folder.
"""

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from medialab_contracts import (
    LibraryFile,
    LibraryTitle,
    MediaType,
    TidyMove,
    TidyPreview,
    TidyTitle,
)

from medialab_orchestrator.services.library import local_path
from medialab_orchestrator.services.media_files import (
    COMPANION_EXTENSIONS,
    is_video,
    media_root,
)
from medialab_orchestrator.services.rename import (
    DISC_FOLDERS,
    EpisodeUnparseableError,
    VersionNames,
    episode_stem,
    is_disc_part,
    is_unfinished,
    parse_episode,
    quality_label,
    season_dir,
    title_dir,
)
from medialab_orchestrator.services.tidy_moves import in_order

NO_MATCH = "Jellyfin has not matched it to a TMDB title"
NO_YEAR = "Jellyfin has no year for it"
OUTSIDE = "it is not in the media folder"
LINKED = "it is a link to another place"
SHARED = "its folder also holds {title}"
DISC = "it is a disc folder"
PARTS = "it is split into parts"
UNFINISHED = "a download is still being placed in it"
TWO_SHOWS = "another folder holds the same show"
TAKEN = "{name} already exists"
KEPT_EPISODE = "{name} keeps its name: Jellyfin has no episode number for it"
KEPT_IN_DOUBT = "{name} keeps its name: Jellyfin says it is {code}"
SWAP = "two of its files would have to swap names"
KEPT_BEHIND = "{name} stays in the old folder: the new one has its own"

_LABELS = {"4K": "2160p", "SD": ""}
"""Jellyfin's measured quality, for a name that does not tell."""
_LABEL_SEPARATOR = " - "
_GIVEN_LABEL = re.compile(r"\d{3,4}[pi]( \(\d+\))?|Copy \d+", re.IGNORECASE)
"""A label medialab gives an episode. Anything else there is an episode title."""
_COMPANION_SEPARATORS = (".", "-")
_TRICKPLAY = ".trickplay"


@dataclass(frozen=True)
class LibraryEntry:
    title: LibraryTitle
    files: list[LibraryFile]


@dataclass
class TidyPlan:
    entries: list[LibraryEntry]
    root: Path
    target: Path | None = None
    folders: list[Path] = field(default_factory=list)
    moves: list[tuple[Path, Path]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    left_alone: str | None = None

    def view(self) -> TidyTitle:
        def shown(path: Path) -> str:
            return path.relative_to(self.root).as_posix()

        first = self.entries[0].title
        moves = [TidyMove(old=shown(old), new=shown(new)) for old, new in self.moves]
        lines = [f"{move.old}\n{move.new}" for move in moves]
        return TidyTitle(
            item_ids=[entry.title.item_id for entry in self.entries],
            media_type=first.media_type,
            title=first.title,
            year=first.year,
            tmdb_id=first.tmdb_id,
            old_folders=[shown(folder) for folder in self.folders if folder != self.root],
            new_folder=self.target.name if self.target else "",
            moves=moves,
            notes=self.notes,
            left_alone=self.left_alone,
            fingerprint=hashlib.sha256("\n".join(lines).encode()).hexdigest(),
        )


class _LeftAloneError(Exception):
    pass


@dataclass
class _Library:
    """What is where, looked up once for all titles."""

    titles_in: dict[Path, dict[str, str]]
    """The titles with a video anywhere below a folder, by item id."""
    top: dict[Path, dict[str, Path]]
    """The entries of each media type's folder, by name without case."""


def plan_library(library: Sequence[LibraryEntry]) -> list[TidyPlan]:
    groups: dict[object, list[LibraryEntry]] = defaultdict(list)
    for entry in library:
        title = entry.title
        same = title.tmdb_id if title.tmdb_id else title.item_id
        groups[(title.media_type, same)].append(entry)
    found = _look_up(library)
    return [_plan(entries, found) for entries in groups.values()]


def preview(plans: Sequence[TidyPlan]) -> TidyPreview:
    changing = [plan for plan in plans if plan.moves or plan.left_alone]
    return TidyPreview(
        titles=sorted((plan.view() for plan in changing), key=lambda t: t.title.casefold()),
        tidy_count=len(plans) - len(changing),
    )


def _look_up(library: Sequence[LibraryEntry]) -> _Library:
    titles_in: dict[Path, dict[str, str]] = defaultdict(dict)
    for entry in library:
        root = media_root(entry.title.media_type)
        for file in entry.files:
            path = local_path(file.path, entry.title.media_type)
            for folder in path.parents if path is not None else ():
                if folder == root:
                    break
                titles_in[folder][entry.title.item_id] = entry.title.title
    roots = {media_root(media_type) for media_type in MediaType}
    top = {
        root: {entry.name.casefold(): entry for entry in root.iterdir()} if root.is_dir() else {}
        for root in roots
    }
    return _Library(titles_in=titles_in, top=top)


def _plan(entries: list[LibraryEntry], library: _Library) -> TidyPlan:
    first = entries[0].title
    plan = TidyPlan(entries=entries, root=media_root(first.media_type))
    try:
        if not first.tmdb_id:
            raise _LeftAloneError(NO_MATCH)
        year = next((e.title.year for e in entries if e.title.year), None)
        if year is None:
            raise _LeftAloneError(NO_YEAR)
        name = title_dir(first.title, year, first.tmdb_id)
        # The host does not tell case apart, so a folder keeps the case it has.
        plan.target = library.top[plan.root].get(name.casefold(), plan.root / name)
        if first.media_type is MediaType.MOVIE:
            _plan_movie(plan, library)
        else:
            _plan_show(plan, library)
        _settle_names(plan)
    except _LeftAloneError as reason:
        plan.moves, plan.notes, plan.left_alone = [], [], str(reason)
    return plan


def _located(plan: TidyPlan, files: Iterable[LibraryFile]) -> dict[Path, list[LibraryFile]]:
    """Each video once, with every episode Jellyfin lists for it."""
    found: dict[Path, list[LibraryFile]] = defaultdict(list)
    for file in files:
        path = local_path(file.path, plan.entries[0].title.media_type)
        if path is None:
            raise _LeftAloneError(OUTSIDE)
        if path.is_dir():
            raise _LeftAloneError(DISC)
        if path.resolve() != plan.root.resolve() / path.relative_to(plan.root):
            raise _LeftAloneError(LINKED)
        found[path].append(file)
    if not found:
        raise _LeftAloneError(OUTSIDE)
    return found


def _check_folders(plan: TidyPlan, library: _Library) -> None:
    own = {entry.title.item_id for entry in plan.entries}
    for folder in plan.folders:
        if folder == plan.root:
            continue
        others = (title for i, title in library.titles_in[folder].items() if i not in own)
        other = next(others, None)
        if other is not None:
            raise _LeftAloneError(SHARED.format(title=other))
        if any(is_unfinished(path) for path in folder.rglob("*")):
            raise _LeftAloneError(UNFINISHED)
    assert plan.target is not None
    if plan.target.name.casefold() in library.top[plan.root] and plan.target not in plan.folders:
        raise _LeftAloneError(TAKEN.format(name=plan.target.name))


def _same(one: Path, other: Path) -> bool:
    return str(one).casefold() == str(other).casefold()


def _plan_movie(plan: TidyPlan, library: _Library) -> None:
    videos = _located(plan, (file for entry in plan.entries for file in entry.files))
    plan.folders = list(dict.fromkeys(path.parent for path in videos))
    if any(folder.name.casefold() in DISC_FOLDERS for folder in plan.folders):
        raise _LeftAloneError(DISC)
    _check_folders(plan, library)
    target = plan.target
    assert target is not None
    # The folder that has the name already keeps what is in it.
    plan.folders.sort(key=lambda folder: folder != target)
    if any(is_disc_part(path.stem) for path in videos):
        raise _LeftAloneError(PARTS)
    labels = {path: _given_label(path, path.parent.name) for path in videos}
    names = VersionNames(_free_of_strangers(videos))
    stems: dict[Path, str] = {}
    # Labels that are there already come first, so that a new one makes way.
    for path in sorted(videos, key=lambda p: (p.parent != target, labels[p] is None, p.name)):
        label = labels[path]
        if path.parent != target and not label:
            label = None
        if label is None:
            label = _label(MediaType.MOVIE, path, videos[path])
        stems[path] = names.versioned(target, target.name, label)
    for folder in plan.folders:
        _move_movie_folder(plan, folder, target, stems)


def _given_label(path: Path, base: str) -> str | None:
    """What follows ``base`` in the name: "" for nothing, None if it is named otherwise."""
    if path.stem.casefold() == base.casefold():
        return ""
    start = base + _LABEL_SEPARATOR
    if not path.stem.casefold().startswith(start.casefold()):
        return None
    label = path.stem[len(start) :]
    return _LABELS.get(label.upper(), label) or None


def _free_of_strangers(videos: Iterable[Path]) -> Callable[[Path, str], bool]:
    """Whether no video that Jellyfin does not list has a name in a folder."""
    known = set(videos)
    seen: dict[Path, set[str]] = {}

    def is_free(folder: Path, stem: str) -> bool:
        if folder not in seen:
            entries = folder.iterdir() if folder.is_dir() else iter(())
            seen[folder] = {e.stem.casefold() for e in entries if e not in known and is_video(e)}
        return stem.casefold() not in seen[folder]

    return is_free


def _plan_show(plan: TidyPlan, library: _Library) -> None:
    if len(plan.entries) > 1:
        raise _LeftAloneError(TWO_SHOWS)
    [entry] = plan.entries
    folder = local_path(entry.title.path, MediaType.SHOW)
    if folder is None or not folder.is_dir() or folder == plan.root:
        raise _LeftAloneError(OUTSIDE)
    videos = _located(plan, entry.files)
    if any(folder not in path.parents for path in videos):
        raise _LeftAloneError(OUTSIDE)
    plan.folders = [folder]
    _check_folders(plan, library)
    target = plan.target
    assert target is not None
    stems: dict[Path, str] = {}
    seasons: dict[Path, int] = {}
    bases: dict[Path, str] = {}
    labels: dict[Path, str | None] = {}
    for path in sorted(videos):
        season, episodes = _episodes(videos[path])
        if season is None or not episodes:
            plan.notes.append(KEPT_EPISODE.format(name=path.name))
            continue
        bases[path] = episode_stem(entry.title.title, season, episodes)
        if _says_otherwise(path, season, episodes):
            code = bases[path].rsplit(" ", 1)[-1]
            plan.notes.append(KEPT_IN_DOUBT.format(name=path.name, code=code))
            continue
        seasons[path] = season
        label = _given_label(path, bases[path])
        in_place = path.parent == target / season_dir(season)
        is_given = _GIVEN_LABEL.fullmatch(label) if label else in_place and label == ""
        labels[path] = label if is_given else None
    names = VersionNames(_free_of_strangers(seasons))
    for path in sorted(seasons, key=lambda p: (labels[p] is None, p)):
        label = labels[path]
        if label is None:
            label = _label(MediaType.SHOW, path, videos[path])
        stems[path] = names.versioned(target / season_dir(seasons[path]), bases[path], label)
    _move_show_folder(plan, folder, target, set(videos), stems, seasons)


def _says_otherwise(path: Path, season: int, episodes: list[int]) -> bool:
    try:
        return parse_episode(path.name) != (season, episodes)
    except EpisodeUnparseableError:
        return False


def _episodes(files: list[LibraryFile]) -> tuple[int | None, list[int]]:
    seasons = {file.season for file in files}
    numbers = {
        number
        for file in files
        if file.episode is not None
        for number in range(file.episode, (file.episode_end or file.episode) + 1)
    }
    return (seasons.pop() if len(seasons) == 1 else None), sorted(numbers)


def _label(media_type: MediaType, path: Path, files: list[LibraryFile]) -> str:
    measured = next((file.resolution for file in files if file.resolution), "")
    return quality_label(media_type, path.name, path.parent.name) or _LABELS.get(measured, measured)


def _names(entries: Iterable[Path], stems: dict[Path, str]) -> dict[Path, tuple[Path, str]]:
    """The entries of one folder that belong to a video of the title, itself
    included: that video, and the entry's new name. One whose name also starts
    with another video's longer name is that one's."""
    entries = list(entries)
    videos = [entry for entry in entries if is_video(entry)]
    found = {}
    for entry in entries:
        owner = entry if entry in videos else _owner(entry, videos)
        if owner in stems:
            found[entry] = (owner, stems[owner] + entry.name[len(owner.stem) :])
    return found


def _owner(entry: Path, videos: list[Path]) -> Path | None:
    if entry.suffix.lower() not in COMPANION_EXTENSIONS | {_TRICKPLAY}:
        return None
    if entry.is_dir() != (entry.suffix.lower() == _TRICKPLAY):
        return None
    own = [
        v for v in videos if entry.name.startswith(tuple(v.stem + c for c in _COMPANION_SEPARATORS))
    ]
    return max(own, key=lambda video: len(video.stem), default=None)


def _move_movie_folder(plan: TidyPlan, folder: Path, target: Path, stems: dict[Path, str]) -> None:
    """Everything of the folder, but from the media type's own folder only what is the title's."""
    entries = sorted(folder.iterdir())
    own = _names(entries, stems)
    for entry in entries:
        if entry in own:
            plan.moves.append((entry, target / own[entry][1]))
        elif folder != plan.root:
            plan.moves.append((entry, target / entry.name))


def _move_show_folder(
    plan: TidyPlan,
    folder: Path,
    target: Path,
    videos: set[Path],
    stems: dict[Path, str],
    seasons: dict[Path, int],
) -> None:
    assert plan.target is not None
    inside = {seasons[video] for video in stems if video.parent == folder}
    # A folder with the episodes of one season is that season's folder.
    if folder != plan.folders[0] and len(inside) == 1:
        target = target.parent / season_dir(inside.pop())
    season_dirs = [plan.target / season_dir(season) for season in set(seasons.values())]
    entries = sorted(folder.iterdir())
    own = _names(entries, stems)
    for entry in entries:
        new = target / entry.name
        if entry in own:
            owner, name = own[entry]
            plan.moves.append((entry, plan.target / season_dir(seasons[owner]) / name))
        elif entry.is_dir() and (
            any(entry in video.parents for video in videos)
            or any(_same(new, needed) for needed in season_dirs)
        ):
            _move_show_folder(plan, entry, new, videos, stems, seasons)
        else:
            plan.moves.append((entry, new))


def _settle_names(plan: TidyPlan) -> None:
    """Drops what stays where it is, and what would take a name that is in use."""
    taken = {str(new).casefold() for old, new in plan.moves if _same(old, new)}
    moves = []
    for old, new in plan.moves:
        if _same(old, new):
            continue
        if str(new).casefold() in taken:
            if is_video(old):
                raise _LeftAloneError(TAKEN.format(name=new.name))
            plan.notes.append(KEPT_BEHIND.format(name=old.name))
            continue
        taken.add(str(new).casefold())
        moves.append((old, new))
    ordered = in_order(moves)
    if ordered is None:
        raise _LeftAloneError(SWAP)
    plan.moves = ordered

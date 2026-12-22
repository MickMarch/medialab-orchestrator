"""What it takes to give titles that are already in the library the names Jellyfin
documents, the same ones ``rename.py`` gives a download. Reads the disk, changes
nothing.

A folder's entries are moved one by one, and a folder that holds no video of the
title goes in one piece. Whatever belongs to a video by name (subtitles,
pictures, trickplay) follows it; the rest keeps its name in the new folder.
"""

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Sequence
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

from medialab_orchestrator.services.library import is_video, local_path, media_root
from medialab_orchestrator.services.rename import (
    DISC_FOLDERS,
    VersionNames,
    episode_stem,
    is_disc_part,
    is_unfinished,
    quality_label,
    season_dir,
    title_dir,
)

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
KEPT_BEHIND = "{name} stays in the old folder: the new one has its own"

_LABELS = {"4K": "2160p", "SD": ""}
"""Jellyfin's measured quality, for a name that does not tell."""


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


def plan_library(library: Sequence[LibraryEntry]) -> list[TidyPlan]:
    groups: dict[object, list[LibraryEntry]] = defaultdict(list)
    for entry in library:
        title = entry.title
        same = title.tmdb_id if title.tmdb_id else title.item_id
        groups[(title.media_type, same)].append(entry)
    owners = _owners(library)
    return [_plan(entries, owners) for entries in groups.values()]


def preview(plans: Sequence[TidyPlan]) -> TidyPreview:
    changing = [plan for plan in plans if plan.moves or plan.left_alone]
    return TidyPreview(
        titles=sorted((plan.view() for plan in changing), key=lambda t: t.title.casefold()),
        tidy_count=len(plans) - len(changing),
    )


def _owners(library: Sequence[LibraryEntry]) -> list[tuple[Path, LibraryTitle]]:
    """Where every video of the library is, to see whose folder is whose."""
    found = [(local_path(f.path, e.title.media_type), e.title) for e in library for f in e.files]
    return [(path, title) for path, title in found if path is not None]


def _plan(entries: list[LibraryEntry], owners: list[tuple[Path, LibraryTitle]]) -> TidyPlan:
    first = entries[0].title
    plan = TidyPlan(entries=entries, root=media_root(first.media_type))
    try:
        if not first.tmdb_id:
            raise _LeftAloneError(NO_MATCH)
        year = next((e.title.year for e in entries if e.title.year), None)
        if year is None:
            raise _LeftAloneError(NO_YEAR)
        plan.target = plan.root / title_dir(first.title, year, first.tmdb_id)
        if first.media_type is MediaType.MOVIE:
            _plan_movie(plan, owners)
        else:
            _plan_show(plan, owners)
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


def _check_folders(plan: TidyPlan, owners: list[tuple[Path, LibraryTitle]]) -> None:
    own = {entry.title.item_id for entry in plan.entries}
    for folder in plan.folders:
        if folder == plan.root:
            continue
        other = next((t for p, t in owners if folder in p.parents and t.item_id not in own), None)
        if other is not None:
            raise _LeftAloneError(SHARED.format(title=other.title))
        if any(is_unfinished(path) for path in folder.rglob("*")):
            raise _LeftAloneError(UNFINISHED)
    assert plan.target is not None
    if _existing(plan.target) is not None and not any(
        _same(folder, plan.target) for folder in plan.folders
    ):
        raise _LeftAloneError(TAKEN.format(name=plan.target.name))


def _same(one: Path, other: Path) -> bool:
    return str(one).casefold() == str(other).casefold()


def _existing(path: Path) -> Path | None:
    """The entry at ``path`` whatever its case: the host does not tell case apart."""
    if not path.parent.is_dir():
        return None
    return next((e for e in path.parent.iterdir() if _same(e, path)), None)


def _plan_movie(plan: TidyPlan, owners: list[tuple[Path, LibraryTitle]]) -> None:
    videos = _located(plan, (file for entry in plan.entries for file in entry.files))
    plan.folders = list(dict.fromkeys(path.parent for path in videos))
    if any(folder.name.casefold() in DISC_FOLDERS for folder in plan.folders):
        raise _LeftAloneError(DISC)
    _check_folders(plan, owners)
    target = plan.target
    assert target is not None
    # The folder that has the name already keeps what is in it.
    plan.folders.sort(key=lambda folder: not _same(folder, target))
    names = VersionNames()
    stems: dict[Path, str] = {}
    for path in sorted(videos, key=lambda p: (not _same(p.parent, target), p.name)):
        if is_disc_part(path.stem):
            raise _LeftAloneError(PARTS)
        label = _label(MediaType.MOVIE, path, videos[path])
        stems[path] = names.versioned(target, target.name, label)
    taken: set[str] = set()
    for folder in plan.folders:
        entries = [p for p in stems if p.parent == folder] if folder == plan.root else None
        _move_entries(plan, folder, target, stems, taken, only=entries)


def _plan_show(plan: TidyPlan, owners: list[tuple[Path, LibraryTitle]]) -> None:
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
    _check_folders(plan, owners)
    target = plan.target
    assert target is not None
    names = VersionNames()
    stems: dict[Path, str] = {}
    seasons: dict[Path, int] = {}
    for path in sorted(videos):
        season, episodes = _episodes(videos[path])
        if season is None or not episodes:
            plan.notes.append(KEPT_EPISODE.format(name=path.name))
            continue
        base = episode_stem(entry.title.title, season, episodes)
        label = _label(MediaType.SHOW, path, videos[path])
        stems[path] = names.versioned(target / season_dir(season), base, label)
        seasons[path] = season
    _move_show_folder(plan, folder, target, set(videos), stems, seasons)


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


def _owner(entry: Path, stems: dict[Path, str]) -> Path | None:
    """The video an entry belongs to by name: itself, its subtitle, its pictures."""
    if entry in stems:
        return entry
    if is_video(entry):
        return None
    own = [
        video
        for video in stems
        if video.parent == entry.parent
        and entry.name.startswith(video.stem)
        and entry.name[len(video.stem) :][:1] in (".", "-")
    ]
    return max(own, key=lambda video: len(video.stem), default=None)


def _move_entries(
    plan: TidyPlan,
    folder: Path,
    target: Path,
    stems: dict[Path, str],
    taken: set[str],
    *,
    only: list[Path] | None = None,
) -> None:
    """Everything of a movie's folder. From the library root only what is its own."""
    for entry in sorted(folder.iterdir()):
        owner = _owner(entry, stems)
        if only is not None and owner not in only:
            continue
        name = entry.name
        if owner is not None:
            name = stems[owner] + entry.name[len(owner.stem) :]
        if name.casefold() in taken:
            plan.notes.append(KEPT_BEHIND.format(name=entry.name))
            continue
        taken.add(name.casefold())
        _add(plan, entry, target / name)


def _move_show_folder(
    plan: TidyPlan,
    folder: Path,
    target: Path,
    videos: set[Path],
    stems: dict[Path, str],
    seasons: dict[Path, int],
) -> None:
    inside = {seasons[video] for video in stems if video.parent == folder}
    # A folder with the episodes of one season is that season's folder.
    if folder != plan.folders[0] and len(inside) == 1:
        target = target.parent / season_dir(inside.pop())
    for entry in sorted(folder.iterdir()):
        owner = _owner(entry, stems)
        if owner is not None:
            assert plan.target is not None
            name = stems[owner] + entry.name[len(owner.stem) :]
            _add(plan, entry, plan.target / season_dir(seasons[owner]) / name)
        elif entry.is_dir() and any(entry in video.parents for video in videos):
            _move_show_folder(plan, entry, target / entry.name, videos, stems, seasons)
        else:
            _add(plan, entry, target / entry.name)


def _add(plan: TidyPlan, old: Path, new: Path) -> None:
    if old == new:
        return
    if any(_same(new, other) for _, other in plan.moves):
        plan.notes.append(KEPT_BEHIND.format(name=old.name))
        return
    plan.moves.append((old, new))

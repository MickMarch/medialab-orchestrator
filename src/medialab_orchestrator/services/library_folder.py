"""Where a new copy of a title belongs: the folder it already has, if any."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from medialab_contracts import LibraryTitle, MediaType

from medialab_orchestrator.services.library import is_video, local_path
from medialab_orchestrator.services.rename import title_dir


def _starts_every_video(folder: Path) -> bool:
    """Whether Jellyfin would show a video named after this folder as another
    version of what is in it: every video there has to start with its name."""
    prefix = folder.name.casefold()
    return all(e.name.casefold().startswith(prefix) for e in folder.iterdir() if is_video(e))


def _folder_of(title: LibraryTitle, root: Path) -> Path | None:
    path = local_path(title.path, title.media_type)
    if path is None:
        return None
    folder = path if title.media_type is MediaType.SHOW else path.parent
    return folder if folder.is_dir() and folder != root else None


def existing_folder(
    titles: Iterable[LibraryTitle],
    *,
    media_type: MediaType,
    root: Path,
    tmdb_id: int,
    title: str,
    year: int,
) -> Path | None:
    """The title's own folder: the one Jellyfin has for it, or one with its
    documented name that Jellyfin has not listed yet. None when a new one is due,
    also when the movie's folder could not hold a second version."""
    known = [
        (t.tmdb_id, folder)
        for t in titles
        if t.media_type is media_type and (folder := _folder_of(t, root)) is not None
    ]
    others = {folder for owner, folder in known if owner != tmdb_id}
    candidates = [folder for owner, folder in known if owner == tmdb_id and tmdb_id]
    candidates += [root / title_dir(title, year, tmdb_id), root / title_dir(title, year)]
    return next(
        (
            folder
            for folder in candidates
            if folder.is_dir()
            and folder not in others
            and (media_type is MediaType.SHOW or _starts_every_video(folder))
        ),
        None,
    )

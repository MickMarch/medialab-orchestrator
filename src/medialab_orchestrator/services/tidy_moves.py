"""Carrying out the moves of one title. Nothing is ever replaced, and the same
moves can be given again after an interruption, or turned around to undo them."""

import contextlib
from collections.abc import Sequence
from pathlib import Path

Move = tuple[Path, Path]


class MoveError(Exception):
    """The title is as it was before."""


def reverse(moves: Sequence[Move]) -> list[Move]:
    return [(new, old) for old, new in reversed(moves)]


def moved(path: Path, moves: Sequence[Move]) -> Path:
    """Where ``path`` is after the moves."""
    for old, new in moves:
        if path == old:
            return new
        if old in path.parents:
            return new / path.relative_to(old)
    return path


def _is_other(new: Path, old: Path) -> bool:
    """Whether something else is at ``new``. A name that differs only in case is
    the same file on the host."""
    return new.exists() and not (old.exists() and new.samefile(old))


def apply_moves(moves: Sequence[Move], root: Path) -> list[str]:
    """Move everything and return the names of what was no longer there.

    All of it or nothing: a file that is in use or a name that is taken puts
    back what was moved."""
    waiting = [(old, new) for old, new in moves if old.exists()]
    gone = [old.name for old, new in moves if not old.exists() and not new.exists()]
    leaving = {old for old, _ in waiting}
    for old, new in waiting:
        if _is_other(new, old) and new not in leaving:
            raise MoveError(f"{new.name} is already there")
    done: list[Move] = []
    try:
        while waiting:
            # A name can be free only once the file that has it has moved on.
            free = [(old, new) for old, new in waiting if not _is_other(new, old)]
            if not free:
                raise MoveError("two files would have to swap names")
            for old, new in free:
                _move(old, new)
                done.append((old, new))
            waiting = [move for move in waiting if move not in free]
    except (OSError, MoveError) as error:
        _put_back(done, root)
        if isinstance(error, MoveError):
            raise
        reason = f"a file could not be moved, it may be in use ({error.strerror})"
        raise MoveError(reason) from error
    _remove_empty_parents([old for old, _ in moves], root)
    return gone


def _move(old: Path, new: Path) -> None:
    new.parent.mkdir(parents=True, exist_ok=True)
    if _is_other(new, old):
        raise MoveError(f"{new.name} is already there")
    old.rename(new)


def _put_back(done: list[Move], root: Path) -> None:
    for old, new in reverse(done):
        with contextlib.suppress(OSError):
            _move(old, new)
    _remove_empty_parents([new for _, new in done], root)


def _remove_empty_parents(paths: Sequence[Path], root: Path) -> None:
    for path in paths:
        parent = path.parent
        while root in parent.parents:
            try:
                parent.rmdir()
            except FileNotFoundError:
                pass
            except OSError:
                break
            parent = parent.parent

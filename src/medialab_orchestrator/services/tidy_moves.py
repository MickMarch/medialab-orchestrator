"""Carrying out the moves of one title, one after the other, in either direction.

The moves are in an order in which every name is free when it is needed, and how
many are done is reported after each. So wherever it stops, by an error or a
crash, it can go on or go back. Nothing is ever replaced."""

import os
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

Move = tuple[Path, Path]
OnMove = Callable[[Move, int], None]
"""The move just made, and how many are done now."""


class MoveError(Exception):
    """This move was not made; those before it were."""


def in_order(moves: Sequence[Move]) -> list[Move] | None:
    """A move to a name another file still has comes after that file's own.
    None when files would have to swap names."""
    waiting, ordered = list(moves), []
    while waiting:
        leaving = {_fold(old) for old, _ in waiting}
        free = [m for m in waiting if _fold(m[1]) not in leaving or _fold(m[1]) == _fold(m[0])]
        if not free:
            return None
        ordered += free
        waiting = [m for m in waiting if m not in free]
    return ordered


def moved(path: Path, move: Move) -> Path:
    """Where ``path`` is after the move."""
    old, new = move
    if path == old:
        return new
    return new / path.relative_to(old) if old in path.parents else path


def go(moves: Sequence[Move], done: int, end: int, on_move: OnMove) -> list[str]:
    """From ``done`` moves made to ``end``. Returns the names of files that are
    not there any more, which is no reason to stop."""
    gone = []
    done = _as_on_disk(moves, done, on_move)
    while done != end:
        forward = end > done
        old, new = moves[done] if forward else moves[done - 1][::-1]
        if os.path.lexists(old):
            _move(old, new)
        elif not os.path.lexists(new):
            gone.append(old.name)
        done += 1 if forward else -1
        on_move((old, new), done)
    return gone


def _as_on_disk(moves: Sequence[Move], done: int, on_move: OnMove) -> int:
    """A crash right after a move leaves the count one behind, in the direction
    it went. Only the files tell which."""
    if done < len(moves) and _is_at(moves[done][1], moves[done][0]):
        on_move(moves[done], done + 1)
        return done + 1
    if done and _is_at(moves[done - 1][0], moves[done - 1][1]):
        on_move(moves[done - 1][::-1], done - 1)
        return done - 1
    return done


def _is_at(here: Path, not_here: Path) -> bool:
    return os.path.lexists(here) and not os.path.lexists(not_here)


def _move(old: Path, new: Path) -> None:
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        # A name that differs only in case is the same file on the host.
        if os.path.lexists(new) and not (new.exists() and old.exists() and new.samefile(old)):
            raise MoveError(f"{new.name} is already there")
        old.rename(new)
    except OSError as error:
        reason = f"{old.name} could not be moved, it may be in use ({error.strerror})"
        raise MoveError(reason) from error


def remove_empty_folders(paths: Iterable[Path], root: Path) -> None:
    """The folders these were in, as far as nothing is left in them."""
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


def _fold(path: Path) -> str:
    return str(path).casefold()

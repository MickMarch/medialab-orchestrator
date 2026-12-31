"""Whether a finished download can be for the show it was picked for, judged by
the sound and the length of its files. See part 3 of ``docs/specs/right-show.md``."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum

from medialab_contracts import Episode, ShowOrigin

from medialab_orchestrator.services.languages import ENGLISH, language_name, language_of
from medialab_orchestrator.services.media_facts import FileFacts

SHORTEST = 0.5
LONGEST = 2.2
"""How far the length may be from the listed one. Two parts of a cartoon that are
listed one by one run a little longer than twice one."""
_MUCH_ALIKE = (frozenset({"cs", "sk"}), frozenset({"sr", "hr", "bs"}))
"""Languages that are tagged as each other."""


class Doubt(Enum):
    LANGUAGE = "language"
    SHARED_NAME = "shared_name"
    LENGTH = "length"


@dataclass(frozen=True)
class CheckedFile:
    facts: FileFacts | None
    """``None`` when the file could not be read."""
    listed_minutes: int | None
    """Of all episodes in the file, when each of them has a length."""


def listed_minutes(episodes: Iterable[Episode], in_file: Iterable[tuple[int, int]]) -> int | None:
    lengths = {(e.season, e.episode): e.runtime_minutes for e in episodes}
    minutes = [lengths.get(key) for key in in_file]
    if not minutes or not all(minutes):
        return None
    return sum(m for m in minutes if m)


def _alike(language: str | None) -> frozenset[str | None]:
    return next((group for group in _MUCH_ALIKE if language in group), frozenset({language}))


def _doubt(file: CheckedFile, origin: ShowOrigin) -> Doubt | None:
    if file.facts is None:
        return None
    sound = {language_of(tag) for tag in file.facts.sound}
    original = language_of(origin.original_language)
    is_known = bool(sound) and None not in sound and original is not None
    if is_known and not sound & _alike(original):
        if ENGLISH not in sound:
            return Doubt.LANGUAGE
        if origin.shares_name:
            return Doubt.SHARED_NAME
    minutes, listed = file.facts.minutes, file.listed_minutes
    if minutes and listed and not listed * SHORTEST <= minutes <= listed * LONGEST:
        return Doubt.LENGTH
    return None


def why_wrong(files: Sequence[CheckedFile], origin: ShowOrigin) -> str | None:
    """Why the download is probably another show, or ``None``. Most of its files
    must say so, of those that could be read."""
    files = [file for file in files if file.facts is not None]
    doubts = [(doubt, file) for file in files if (doubt := _doubt(file, origin)) is not None]
    if len(doubts) * 2 <= len(files):
        return None
    most = Counter(doubt for doubt, _ in doubts).most_common(1)[0][0]
    return _text(most, next(file for doubt, file in doubts if doubt is most), origin)


def _text(doubt: Doubt, file: CheckedFile, origin: ShowOrigin) -> str:
    assert file.facts is not None
    if doubt is Doubt.LENGTH:
        return f"it runs {file.facts.minutes:.0f} minutes instead of {file.listed_minutes}"
    known = dict.fromkeys(language_of(tag) for tag in file.facts.sound)
    sound = " and ".join(language_name(code) for code in known if code)
    text = f"the sound is {sound}, not {language_name(language_of(origin.original_language) or '')}"
    if doubt is Doubt.SHARED_NAME:
        text += ", and another show has the same name"
    return text

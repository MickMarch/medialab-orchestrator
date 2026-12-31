"""Prints the sound languages and the length of video files, one line of JSON each.

Runs as a process of its own (``media_facts``) and imports nothing of the gateway,
so that a harmful file meets as little as possible.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from io import SEEK_SET
from typing import BinaryIO

import av

_SECONDS_PER_MINUTE = 60
_OPEN_OPTIONS = {
    # A file can be a list that points elsewhere, whatever its name says.
    "protocol_whitelist": "file",
    "format_whitelist": "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,mpegts",
}
_MATROSKA = "matroska"

# Matroska element ids and values.
_SEGMENT = 0x18538067
_TRACKS = 0x1654AE6B
_CLUSTER = 0x1F43B675
_TRACK_ENTRY = 0xAE
_TRACK_TYPE = 0x83
_LANGUAGES = frozenset({0x22B59C, 0x22B59D})
_SOUND = 2
_BITS = 8


def _number(file: BinaryIO, *, keeps_marker: bool) -> int | None:
    """A Matroska number, whose first set bit says how many bytes it has. ``None``
    at the end of the file, and for a size that is not known."""
    first = file.read(1)
    if not first or not first[0]:
        return None
    length = _BITS - first[0].bit_length()
    rest = file.read(length)
    if len(rest) < length:
        return None
    value = int.from_bytes(first + rest, "big")
    if keeps_marker:
        return value
    marker = 1 << (_BITS - 1) * (length + 1)
    size = value & (marker - 1)
    return None if size == marker - 1 else size


def _elements(file: BinaryIO, end: int | None) -> Iterator[tuple[int, int | None]]:
    """The id and the end of every element up to ``end``; the file stands at its content."""
    while end is None or file.tell() < end:
        element, size = _number(file, keeps_marker=True), _number(file, keeps_marker=False)
        if element is None:
            return
        after = None if size is None else file.tell() + size
        yield element, after
        if after is None:
            return
        file.seek(after, SEEK_SET)


def _tagged_sound(file: BinaryIO) -> list[bool]:
    """For every sound track of a Matroska file whether it names a language. The
    library reads a missing one as English, the default of the format."""
    tagged: list[bool] = []
    for top, segment_end in _elements(file, None):
        if top != _SEGMENT:
            continue
        for part, tracks_end in _elements(file, segment_end):
            if part == _CLUSTER:
                return tagged
            if part != _TRACKS:
                continue
            for entry, entry_end in _elements(file, tracks_end):
                if entry != _TRACK_ENTRY:
                    continue
                kind, has_language = 0, False
                for field, field_end in _elements(file, entry_end):
                    has_language |= field in _LANGUAGES
                    if field == _TRACK_TYPE and field_end is not None:
                        kind = int.from_bytes(file.read(field_end - file.tell()), "big")
                if kind == _SOUND:
                    tagged.append(has_language)
            return tagged
    return tagged


def read(path: str) -> tuple[list[str], float | None]:
    with av.open(path, options=_OPEN_OPTIONS) as container:
        length = container.duration
        sound = [track.language or "" for track in container.streams.audio]
        is_matroska = _MATROSKA in container.format.name
    if is_matroska:
        with open(path, "rb") as file:
            tagged = _tagged_sound(file)
        if len(tagged) == len(sound):
            sound = [tag if has_tag else "" for tag, has_tag in zip(sound, tagged, strict=True)]
    return sound, length / av.time_base / _SECONDS_PER_MINUTE if length else None


def main() -> None:
    for path in json.load(sys.stdin):
        sound, minutes = None, None
        try:
            sound, minutes = read(path)
        except Exception as exc:
            print(f"{path}: {exc}", file=sys.stderr)
        print(json.dumps([sound, minutes]), flush=True)


if __name__ == "__main__":
    main()

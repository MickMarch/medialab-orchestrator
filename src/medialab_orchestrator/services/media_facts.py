"""The sound languages and the length of video files, read from the files.

The reading runs in a process of its own (``media_reader``): a broken file can stall
or crash the library that opens it, and must not take the gateway along.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from medialab_orchestrator.core.logger import app_logger

FILES_AT_ONCE = 10
READ_TIMEOUT_SECONDS = 60
BROKEN_MAX = 5
"""So many files may stall or crash the reader before the rest is left unread."""
_READER = "medialab_orchestrator.services.media_reader"
# The keys of the gateway stay out of the process that opens the files.
_PASSED_ON = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "VIRTUAL_ENV", "PYTHONPATH")


@dataclass(frozen=True)
class FileFacts:
    sound: tuple[str, ...] = ()
    """The language tag of every sound track, empty for one without."""
    minutes: float | None = None


def read_facts(paths: Sequence[Path]) -> dict[Path, FileFacts]:
    """What could be read. A file that could not is left out."""
    facts: dict[Path, FileFacts] = {}
    start = broken = 0
    while start < len(paths) and broken < BROKEN_MAX:
        asked = paths[start : start + FILES_AT_ONCE]
        answers = _ask(asked)
        for path, (sound, minutes) in zip(asked, answers, strict=False):
            if sound is not None:
                facts[path] = FileFacts(tuple(sound), minutes)
        start += len(answers)
        if len(answers) < len(asked):
            app_logger.warning("Media facts: the reader broke at %s", asked[len(answers)].name)
            start += 1
            broken += 1
    return facts


def _ask(paths: Sequence[Path]) -> list[tuple[list[str] | None, float | None]]:
    """One answer per file in order, up to the one that broke the reader."""
    try:
        done = subprocess.run(
            [sys.executable, "-m", _READER],
            input=json.dumps([str(path) for path in paths]).encode(),
            capture_output=True,
            check=False,
            env={name: os.environ[name] for name in _PASSED_ON if name in os.environ}
            | {"PYTHONUTF8": "1"},
            timeout=READ_TIMEOUT_SECONDS,
        )
        out, errors = done.stdout, done.stderr
    except subprocess.TimeoutExpired as exc:
        out, errors = exc.stdout or b"", exc.stderr or b""
    if errors:
        app_logger.warning("Media facts: %s", errors.decode("utf-8", errors="replace").strip())
    # What follows the last line break was cut off.
    return [json.loads(line) for line in out.split(b"\n")[:-1]]

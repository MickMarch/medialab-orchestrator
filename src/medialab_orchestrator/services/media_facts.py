"""The sound languages and the length of video files, read from the files.

The reading runs in a process of its own: a broken file can stall or crash the
library that opens it, and must not take the gateway along.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from medialab_orchestrator.core.logger import app_logger

READ_TIMEOUT_SECONDS = 120
_SECONDS_PER_MINUTE = 60
_OPEN_OPTIONS = {
    # A file can be a list that points elsewhere, whatever its name says.
    "protocol_whitelist": "file",
    "format_whitelist": "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,mpegts",
}


@dataclass(frozen=True)
class FileFacts:
    sound: tuple[str, ...] = ()
    """The language tag of every sound track, empty for one without."""
    minutes: float | None = None


def read_facts(paths: Sequence[Path]) -> dict[Path, FileFacts]:
    """What could be read. A file that could not is left out."""
    if not paths:
        return {}
    try:
        done = subprocess.run(
            [sys.executable, "-m", __name__],
            input=json.dumps([str(path) for path in paths]),
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=READ_TIMEOUT_SECONDS,
        )
        lines = done.stdout.splitlines()
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or b""
        # The last line can be cut off.
        text = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
        lines = text.splitlines()[:-1]
    facts = {}
    for line in lines:
        index, sound, minutes = json.loads(line)
        facts[paths[index]] = FileFacts(tuple(sound), minutes)
    if len(facts) < len(paths):
        app_logger.warning("Media facts: %d of %d files read", len(facts), len(paths))
    return facts


def _read(path: str) -> FileFacts:
    import av

    with av.open(path, options=_OPEN_OPTIONS) as container:
        length = container.duration
        return FileFacts(
            sound=tuple(track.language or "" for track in container.streams.audio),
            minutes=length / av.time_base / _SECONDS_PER_MINUTE if length else None,
        )


def _main() -> None:
    for index, path in enumerate(json.load(sys.stdin)):
        try:
            facts = asdict(_read(path))
        except Exception as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            continue
        print(json.dumps([index, facts["sound"], facts["minutes"]]), flush=True)


if __name__ == "__main__":
    _main()

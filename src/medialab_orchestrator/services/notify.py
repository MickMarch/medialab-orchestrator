"""Discord wording, and the channel webhook: one POST, never raising.

The only httpx use outside ``clients/``: a webhook is not a medialab service
with a key and an error envelope, so the downstream client base does not fit.
"""

from __future__ import annotations

import re
from enum import Enum

import httpx
from medialab_contracts import MediaType, NoticeDetail

from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.store.jobs import PipelineJob

_TIMEOUT_SECONDS = 10.0
_CONTENT_KEY = "content"
_MARKDOWN = re.compile(r"([\\*_~`|>\[\]])")
# Discord refuses a longer message.
MESSAGE_MAX_LENGTH = 2000
_DISCREET_MESSAGE = "Check web UI for new media"
_DISCREET_NEWS = "There is news about something you added."
_DISCREET_ATTENTION = "Something needs you."
TEST_MESSAGE = "Test message: media notices reach you here"
WELCOME_MESSAGE = "Fine, you may talk to me. Write a title to search for it, or use the menu."
MESSAGES_ARE_ON = (
    "I also tell you when new media is ready to watch."
    " Write `messages off` if you do not want that."
)


class Arrival(Enum):
    """What a finished download is to its reader, as the end of the sentence."""

    PLAIN = "is ready to watch"
    CAM = "is ready to watch in cam quality"
    CAM_FOR_NOW = "is ready to watch in cam quality. The home release replaces it later."
    REPLACES_CAM = "is ready to watch as home release, replacing the cam"


def media_notice(
    job: PipelineJob, arrival: Arrival = Arrival.PLAIN, added_by: str | None = None
) -> str:
    """One finished download, such as ``Stick Season 2 Episode 3 is ready to watch``,
    with ``, added by Alex`` when the reader is told who added it."""
    parts = [job.resolved_title or job.release_name]
    if job.media_type is MediaType.SHOW and job.season is not None:
        parts.append(f"Season {job.season}")
        if job.episode is not None:
            parts.append(f"Episode {job.episode}")
    what, *more = arrival.value.split(". ", 1)
    if added_by:
        what = f"{what}, added by {added_by}"
    return ". ".join([f"{' '.join(parts)} {what}", *more])


def season_name(job: PipelineJob) -> str:
    return f"{job.resolved_title or job.release_name} Season {job.season}"


def season_notice(season: str, episodes: int, newest: int, added_by: str | None = None) -> str:
    """The episodes of a season that came in together, as one line."""
    added = f", added by {added_by}" if added_by else ""
    return f"{season}: {episodes} episodes are ready to watch{added}. Just added: Episode {newest}"


def media_message(lines: list[str], detail: NoticeDetail) -> str:
    """One message for all ``lines``. Anything but ``full`` names no title."""
    return _joined(lines) if detail is NoticeDetail.FULL else _DISCREET_MESSAGE


def news_message(lines: list[str], detail: NoticeDetail) -> str:
    """As ``media_message``, for release dates."""
    return _joined(lines) if detail is NoticeDetail.FULL else _DISCREET_NEWS


def attention_message(lines: list[str], detail: NoticeDetail) -> str:
    """As ``media_message``, for what an admin has to look at."""
    return _joined(lines) if detail is NoticeDetail.FULL else _DISCREET_ATTENTION


def _plain(line: str) -> str:
    """Shown as it is written, on one line: names and titles come from outside, and
    could hold a link that reads as something else."""
    return _MARKDOWN.sub(r"\\\1", " ".join(line.split()))


def _joined(lines: list[str]) -> str:
    lines = [_plain(line) for line in lines]
    message = "\n".join(lines)
    shown = len(lines)
    while len(message) > MESSAGE_MAX_LENGTH and shown:
        shown -= 1
        message = "\n".join([*lines[:shown], f"and {len(lines) - shown} more, see the web UI"])
    return message


async def post_discord(webhook_url: str, content: str) -> None:
    """Post ``content`` to the channel webhook. A failure is logged and dropped;
    a notice must never fail the submission it reports."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(webhook_url, json={_CONTENT_KEY: content})
            response.raise_for_status()
    except httpx.HTTPError as exc:
        app_logger.warning("Discord notice failed: %s", exc)

"""Dealing with the items that need somebody, and telling the admins about them.

An item is dealt with once: every press is checked against the list as it is then.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from fastapi import status as fastapi_status
from medialab_contracts import (
    ATTENTION_CHOICES,
    AttentionAction,
    AttentionItem,
    AttentionKind,
    AttentionResult,
    FollowLevel,
    MediaType,
    MovieStage,
    NoticeDetail,
    OverLimitDecision,
    Role,
)

from medialab_orchestrator.clients.pace import run_in_background
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.deps import AppContext
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.services.adding import decide_over_limit
from medialab_orchestrator.services.another_copy import (
    NoOtherCopyError,
    OtherCopyTooLargeError,
    try_another_copy,
)
from medialab_orchestrator.services.attention import is_held
from medialab_orchestrator.services.attention_items import (
    admin_text,
    can_try_another,
    is_fetched_by_follow,
    is_series_in_parts,
    is_with_admin,
    items_for,
    job_of,
    message_line,
    name_of,
    only_admin,
    scoped_title,
)
from medialab_orchestrator.services.dismiss import stop_and_dismiss
from medialab_orchestrator.services.household import EMERGENCY, Asker, admin_only
from medialab_orchestrator.services.movies import movie_stage, retry
from medialab_orchestrator.services.redo import delete_stuck
from medialab_orchestrator.services.release_news import level_of
from medialab_orchestrator.services.retry import KEEP_WAITING_FOR, retry_job
from medialab_orchestrator.store import JobStatus, PipelineJob, Verdict
from medialab_orchestrator.store.attention import DoneWith, Mark

TELL_EVERY_SECONDS = 60
TOLD_AFTER = timedelta(hours=24)
"""When an admin hears about a stuck download that its owner does nothing about."""
LIBRARY_EVERY = timedelta(minutes=15)

_SAME = {
    AttentionAction.ALLOW: AttentionAction.ADD_REST,
    AttentionAction.ADD_REST: AttentionAction.ALLOW,
    AttentionAction.DECLINE: AttentionAction.LEAVE,
    AttentionAction.LEAVE: AttentionAction.DECLINE,
}
"""The button of one item gets another name once part of the title was added."""

_STILL_STUCK = frozenset({JobStatus.FAILED, JobStatus.NEEDS_ATTENTION})


def _conflict(detail: str) -> AppException:
    return AppException(
        status_code=fastapi_status.HTTP_409_CONFLICT, code=ErrorCode.INVALID_INPUT, detail=detail
    )


def _taken_care_of() -> AppException:
    return _conflict("Already taken care of.")


async def attention_for(ctx: AppContext, asker: Asker) -> list[AttentionItem]:
    return items_for(ctx, asker, (await ctx.coming_up.current()).attention)


async def act(
    ctx: AppContext, asker: Asker, item_id: str, action: AttentionAction
) -> AttentionResult:
    if item_id in ctx.attention.being_handled:
        raise _taken_care_of()
    ctx.attention.being_handled.add(item_id)
    try:
        ctx.coming_up.forget()
        items = await attention_for(ctx, asker)
        item = next((i for i in items if i.id == item_id), None)
        if item is None or not {action, _SAME.get(action)} & set(item.actions):
            raise _taken_care_of()
        if action in ATTENTION_CHOICES:
            raise _conflict("This needs a choice first.")
        if action in _SEARCHING:
            # Several pressed in a row wait for each other instead of being refused.
            run_in_background()
        text = await _HANDLERS[action](ctx, asker, item)
        ctx.coming_up.forget()
        return AttentionResult(text=text)
    finally:
        ctx.attention.being_handled.discard(item_id)


# What the buttons do


def _job(ctx: AppContext, item: AttentionItem) -> PipelineJob:
    job = job_of(ctx, item)
    if job is None:
        raise _taken_care_of()
    return job


async def _try_another(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    stuck = _job(ctx, item)
    if is_series_in_parts(ctx, stuck):
        await _delete(ctx, stuck)
        ctx.watchlist.clear_submissions_of_job(stuck.tmdb_id, stuck.id)
        ctx.attention.forget(item.id)
        ctx.follow_poller.wake(stuck.tmdb_id)
        return f"{name_of(item)} is looked for season by season."
    try:
        return await _other_copy(ctx, asker, item, stuck)
    except (NoOtherCopyError, OtherCopyTooLargeError) as exc:
        if asker.is_admin:
            raise _conflict(str(exc)) from exc
        ctx.attention.ask_admin(item.id)
        return f"{exc} {admin_text(only_admin(ctx))}"


async def _other_copy(
    ctx: AppContext, asker: Asker, item: AttentionItem, stuck: PipelineJob
) -> str:
    job = await try_another_copy(ctx, asker, stuck, title=item.title)
    if job.status in _STILL_STUCK:
        return f"{scoped_title(item)} is still stuck. The other copy did not start."
    return f"Another copy of {scoped_title(item)} is on its way."


async def _try_again(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    if item.kind is AttentionKind.MOVIE_STOPPED:
        retry(ctx.watchlist, ctx.store, item.tmdb_id)
        ctx.follow_poller.movies.wake()
        ctx.attention.forget(item.id)
        return f"Looking for {item.title} again."
    job = await retry_job(_job(ctx, item), store=ctx.store, torrent=ctx.torrent, worker=ctx.worker)
    if job.status in _STILL_STUCK:
        # The health poll goes on with it, and flags it again when that is no use.
        return f"{scoped_title(item)} did not work yet. It is tried a few more times."
    ctx.attention.forget(item.id)
    if job.status is JobStatus.DONE:
        return f"{scoped_title(item)} is ready to watch."
    return f"{scoped_title(item)} goes on."


async def _keep_waiting(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    await _try_again(ctx, asker, item)
    return (
        f"The download of {scoped_title(item)} goes on. If nobody shares it within"
        f" {KEEP_WAITING_FOR.days} days, it is back here."
    )


async def _right_show(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    ctx.store.update_job(_held(ctx, item).id, verdict=Verdict.RIGHT)
    return await _try_again(ctx, asker, item)


async def _wrong_show(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    """Auto-download looks again itself, for all that this one was to bring."""
    job = ctx.store.update_job(_held(ctx, item).id, verdict=Verdict.WRONG)
    is_fetched = is_fetched_by_follow(ctx, job)
    if not is_fetched and can_try_another(job):
        try:
            return await _other_copy(ctx, asker, item, job)
        except (NoOtherCopyError, OtherCopyTooLargeError) as exc:
            await _delete_wrong(ctx, job)
            ctx.attention.forget(item.id)
            return f"It is deleted. {exc}"
    await _delete_wrong(ctx, job)
    ctx.attention.forget(item.id)
    if not is_fetched:
        return f"It is deleted. {scoped_title(item)} is not looked for by itself."
    ctx.follow_poller.wake(job.tmdb_id)
    return f"It is deleted. Another copy of {scoped_title(item)} is looked for."


def _held(ctx: AppContext, item: AttentionItem) -> PipelineJob:
    job = _job(ctx, item)
    if not is_held(job):
        raise _taken_care_of()
    return job


async def _delete_wrong(ctx: AppContext, job: PipelineJob) -> None:
    """What it was to bring is wanted again, also by a show that is paused now."""
    await _delete(ctx, job)
    ctx.watchlist.clear_submissions_of_job(job.tmdb_id, job.id)


async def _delete(ctx: AppContext, job: PipelineJob) -> None:
    await delete_stuck(job, store=ctx.store, torrent=ctx.torrent, jellyfin=ctx.jellyfin)


async def _give_up(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    if item.kind is AttentionKind.STUCK_DOWNLOAD:
        await stop_and_dismiss(
            _job(ctx, item), store=ctx.store, watchlist=ctx.watchlist, torrent=ctx.torrent
        )
    if item.media_type is MediaType.MOVIE:
        _stop_looking_for(ctx, item.tmdb_id)
    ctx.attention.forget(item.id)
    return f"{scoped_title(item)} is not added."


def _stop_looking_for(ctx: AppContext, tmdb_id: int) -> None:
    """Without its download the movie would only be listed as stopped. One of which
    another download goes on stays."""
    movie = ctx.watchlist.get(MediaType.MOVIE, tmdb_id)
    if movie is None or movie.movie is None or level_of(movie) is not FollowLevel.DOWNLOAD:
        return
    stage = movie_stage(movie.movie, ctx.watchlist.movie_jobs(tmdb_id), ctx.store)
    if stage is MovieStage.STOPPED:
        ctx.watchlist.remove(MediaType.MOVIE, tmdb_id)
        ctx.limits.requests.drop_title(MediaType.MOVIE, tmdb_id, None)


async def _ask_admin(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    ctx.attention.ask_admin(item.id)
    return admin_text(only_admin(ctx))


async def _decide_limit(ctx: AppContext, item: AttentionItem, *, is_allowed: bool) -> None:
    assert item.media_type is not None
    await decide_over_limit(
        ctx,
        item.media_type,
        item.tmdb_id,
        OverLimitDecision(season=item.season, episode=item.episode, is_allowed=is_allowed),
    )
    ctx.attention.forget(item.id)


async def _allow(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    await _decide_limit(ctx, item, is_allowed=True)
    return f"{scoped_title(item)} is being added."


async def _decline(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    await _decide_limit(ctx, item, is_allowed=False)
    return f"Nothing more of {name_of(item)} is added."


async def _keep(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    ctx.done_with.drop(item.item_id or "")
    ctx.attention.forget(item.id)
    return f"{item.title} stays in the library."


def _person_id(asker: Asker, item: AttentionItem) -> str:
    """Never from Discord, where another account may be behind the name."""
    if not asker.is_admin or asker.is_from_discord:
        raise admin_only()
    return item.id.removeprefix("person-")


async def _approve(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    person = ctx.household.approve(_person_id(asker, item), Role.GENERAL)
    return f"{person.name} can use medialab now."


async def _approve_admin(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    person = ctx.household.approve(_person_id(asker, item), Role.ADMIN)
    return f"{person.name} can use medialab now, as an admin."


async def _refuse(ctx: AppContext, asker: Asker, item: AttentionItem) -> str:
    ctx.household.remove(_person_id(asker, item))
    return f"{item.title} was not let in."


_HANDLERS: dict[AttentionAction, Callable[[AppContext, Asker, AttentionItem], Awaitable[str]]] = {
    AttentionAction.KEEP_WAITING: _keep_waiting,
    AttentionAction.TRY_ANOTHER: _try_another,
    AttentionAction.TRY_AGAIN: _try_again,
    AttentionAction.GIVE_UP: _give_up,
    AttentionAction.ASK_ADMIN: _ask_admin,
    AttentionAction.ADD_REST: _allow,
    AttentionAction.ALLOW: _allow,
    AttentionAction.LEAVE: _decline,
    AttentionAction.DECLINE: _decline,
    AttentionAction.KEEP: _keep,
    AttentionAction.APPROVE: _approve,
    AttentionAction.APPROVE_ADMIN: _approve_admin,
    AttentionAction.REFUSE: _refuse,
    AttentionAction.RIGHT_SHOW: _right_show,
    AttentionAction.WRONG_SHOW: _wrong_show,
}


_SEARCHING = frozenset({AttentionAction.TRY_ANOTHER, AttentionAction.WRONG_SHOW})


async def done_with(ctx: AppContext, asker: Asker, item_id: str) -> AttentionResult:
    """Somebody does not need a title anymore. An admin decides."""
    title = (await ctx.jellyfin.library_title_files(item_id)).title
    ctx.done_with.add(
        DoneWith(
            item_id=item_id,
            media_type=title.media_type,
            tmdb_id=title.tmdb_id,
            title=title.title,
            year=str(title.year) if title.year else None,
            size_bytes=title.size_bytes,
            owner_id=asker.id or "",
        )
    )
    admin = only_admin(ctx) or "An admin"
    return AttentionResult(text=f"Thank you. {admin} decides whether {title.title} goes.")


# Telling the admins


async def run(ctx: AppContext) -> None:
    looked_at_library = datetime.min.replace(tzinfo=UTC)
    while True:
        await asyncio.sleep(TELL_EVERY_SECONDS)
        try:
            if ctx.done_with.all() and datetime.now(UTC) - looked_at_library > LIBRARY_EVERY:
                looked_at_library = datetime.now(UTC)
                await drop_what_is_gone(ctx)
            await tell_admins(ctx)
        except Exception as exc:  # noqa: BLE001 - the loop must go on
            app_logger.warning("Attention list not looked at: %s", exc)


async def drop_what_is_gone(ctx: AppContext) -> None:
    """Titles that left the library in another way."""
    there = {title.item_id for title in (await ctx.jellyfin.library_titles()).titles}
    for title in ctx.done_with.all():
        # An empty library is one that could not be read.
        if there and title.item_id not in there:
            ctx.done_with.drop(title.item_id)


async def tell_admins(ctx: AppContext) -> None:
    """One message per item, when it is for them. While messages are off none is
    owed; while no admin can get one, it waits."""
    items = await attention_for(ctx, EMERGENCY)
    marks = ctx.attention.keep([item.id for item in items])
    due = [
        item
        for item in items
        if not marks[item.id].is_told and _is_for_admins(ctx, item, marks[item.id])
    ]
    if not due:
        return
    if config.media_notice_detail is not NoticeDetail.OFF:
        admins = {p.discord_user_id: p.id for p in ctx.household.admins() if p.discord_user_id}

        def line(item: AttentionItem, discord_user_id: str) -> str:
            is_theirs = item.added_by and item.added_by.id == admins[discord_user_id]
            return message_line(
                item, item.added_by.name if item.added_by and not is_theirs else None
            )

        lines = {
            f"{item.id}@{marks[item.id].first_seen.isoformat()}": {
                admin: line(item, admin) for admin in admins
            }
            for item in due
        }
        if not ctx.notices.add_attention(lines):
            return
    ctx.attention.told([item.id for item in due])


def _is_for_admins(ctx: AppContext, item: AttentionItem, mark: Mark) -> bool:
    if item.kind is not AttentionKind.STUCK_DOWNLOAD or item.added_by is None:
        return True
    job = job_of(ctx, item)
    if job is None or not ctx.limits.apply_to(item.added_by.id):
        return job is not None
    return is_with_admin(job, mark) or datetime.now(UTC) - mark.first_seen > TOLD_AFTER

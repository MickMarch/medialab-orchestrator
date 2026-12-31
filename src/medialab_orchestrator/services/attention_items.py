"""One list of what needs somebody: what it says, and what a person can do about each
item. See "Part 4" in ``docs/specs/household.md``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from medialab_contracts import (
    AddedBy,
    AttentionAction,
    AttentionCause,
    AttentionItem,
    AttentionKind,
    FollowLevel,
    HouseholdPerson,
    LimitReason,
    MediaType,
)

from medialab_orchestrator.core.deps import AppContext
from medialab_orchestrator.services.attention import MAY_BE_WRONG_PREFIX, is_held
from medialab_orchestrator.services.household import Asker
from medialab_orchestrator.services.redo import is_redoable, is_stuck
from medialab_orchestrator.services.release_news import level_of
from medialab_orchestrator.services.storage import BYTES_PER_GB
from medialab_orchestrator.store import JobNotFoundError, PipelineJob
from medialab_orchestrator.store.attention import DoneWith, Mark

TRIES_MAX = 2
"""After so many other copies a general user's download goes to an admin."""

_CAUSE_TEXT = {
    AttentionCause.TORRENT_GONE: "The download is gone.",
    AttentionCause.DOWNLOAD_ERROR: "The copy stopped downloading.",
    AttentionCause.NOBODY_SHARES: "Nobody is sharing it.",
    AttentionCause.RENAME: "It was downloaded, but could not be put in the library.",
    AttentionCause.SCAN: "It is in the library, but Jellyfin did not hear about it.",
}
_NOT_STARTED_TEXT = "The download did not start."
_OTHER_CAUSE_TEXT = "Something went wrong with it."
_PLACING_CAUSES = frozenset({AttentionCause.RENAME, AttentionCause.SCAN})
_HELD_ACTIONS = (AttentionAction.RIGHT_SHOW, AttentionAction.WRONG_SHOW)
_ON_THE_WEBSITE_TEXT = "Let them in on the website, in Settings under People."


@dataclass(frozen=True)
class _View:
    """What the wording and the buttons depend on."""

    asker: Asker
    names: dict[str, AddedBy]
    marks: dict[str, Mark]
    admin: str | None

    def owner(self, item: AttentionItem) -> str | None:
        """The name of whoever it is about, unless that is the person who asks."""
        if item.added_by is None or item.added_by.id == self.asker.id:
            return None
        known = self.names.get(item.added_by.id)
        return known.name if known else None


def size_text(size_bytes: int) -> str:
    size = size_bytes / BYTES_PER_GB
    return f"{size:.0f} GB" if size >= 1 else f"{size:.1f} GB"


def name_of(item: AttentionItem) -> str:
    """``The Office (UK, 2001)`` when another show has the name, else the title."""
    if not item.country:
        return item.title
    return f"{item.title} ({', '.join(part for part in (item.country, item.year) if part)})"


def scoped_title(item: AttentionItem) -> str:
    """``Severance S2 E6``, ``Severance season 2`` or ``Arrival``."""
    name = name_of(item)
    if item.season is None:
        return name
    if item.episode is None:
        return f"{name} season {item.season}"
    return f"{name} S{item.season} E{item.episode}"


def job_of(ctx: AppContext, item: AttentionItem) -> PipelineJob | None:
    try:
        return ctx.store.get_job_by_id(item.job_id or "")
    except JobNotFoundError:
        return None


def can_try_another(job: PipelineJob) -> bool:
    """There is a title and a scope to search for, and nothing of it in the library."""
    is_known = bool(job.tmdb_id) and (job.media_type is MediaType.MOVIE or job.season is not None)
    return is_known and is_redoable(job)


def is_series_in_parts(ctx: AppContext, job: PipelineJob) -> bool:
    """Whether a stuck download of a whole show can go on season by season:
    Auto-download sent it and still fetches the show."""
    return job.season is None and is_stuck(job) and is_fetched_by_follow(ctx, job)


def is_fetched_by_follow(ctx: AppContext, job: PipelineJob) -> bool:
    """Whether Auto-download sent it and still fetches the show."""
    if job.media_type is not MediaType.SHOW:
        return False
    submissions = ctx.watchlist.submissions(job.tmdb_id).values()
    item = ctx.watchlist.get(MediaType.SHOW, job.tmdb_id)
    is_fetched = item is not None and level_of(item) is FollowLevel.DOWNLOAD
    return is_fetched and any(job_id == job.id for _, job_id in submissions)


def is_with_admin(job: PipelineJob, mark: Mark | None) -> bool:
    """Whether whoever added it cannot do anything about it anymore."""
    is_asked = mark is not None and mark.is_asked
    return is_asked or job.tries >= TRIES_MAX or not can_try_another(job)


def admin_text(admin: str | None) -> str:
    return f"{admin or 'An admin'} is on it."


def only_admin(ctx: AppContext) -> str | None:
    """The name of the admin, when there is only one."""
    admins = ctx.household.admins()
    return admins[0].name if len(admins) == 1 else None


def items_for(
    ctx: AppContext, asker: Asker, problems: Iterable[AttentionItem]
) -> list[AttentionItem]:
    """Everything for an admin, and for anyone else their own stuck downloads.
    ``problems`` come from the Coming Up page."""
    view = _View(asker, ctx.household.names(), ctx.attention.marks(), only_admin(ctx))
    if asker.is_admin:
        items = [_person_item(person) for person in ctx.household.waiting()]
        items += problems
        items += [_done_item(title) for title in ctx.done_with.all()]
    else:
        items = [
            item
            for item in problems
            if item.kind is AttentionKind.STUCK_DOWNLOAD
            and item.added_by is not None
            and item.added_by.id == asker.id
        ]
    return [done for item in items if (done := _dressed(ctx, view, item)) is not None]


def _person_item(person: HouseholdPerson) -> AttentionItem:
    return AttentionItem(
        id=f"person-{person.id}",
        kind=AttentionKind.NEW_PERSON,
        title=person.name,
        added_by=AddedBy(id=person.id, name=person.name),
    )


def _done_item(title: DoneWith) -> AttentionItem:
    return AttentionItem(
        id=f"done-{title.item_id}",
        kind=AttentionKind.DONE_WITH,
        media_type=title.media_type,
        tmdb_id=title.tmdb_id or 0,
        title=title.title,
        year=title.year,
        item_id=title.item_id,
        added_by=AddedBy(id=title.owner_id, name=""),
        size_bytes=title.size_bytes,
    )


def _dressed(ctx: AppContext, view: _View, item: AttentionItem) -> AttentionItem | None:
    """With its text and its buttons; ``None`` when it was dealt with just now."""
    if item.kind is AttentionKind.STUCK_DOWNLOAD:
        job = job_of(ctx, item)
        if job is None:
            return None
        text, actions = _stuck(ctx, view, item, job)
    elif item.kind is AttentionKind.OVER_LIMIT:
        text, actions = _over_limit(ctx, view, item)
    elif item.kind is AttentionKind.MOVIE_STOPPED:
        text = f"{_waiting_for(view, item)} The download stopped."
        actions = [
            AttentionAction.TRY_AGAIN,
            AttentionAction.CHOOSE_VERSION,
            AttentionAction.GIVE_UP,
        ]
    elif item.kind is AttentionKind.DONE_WITH:
        who = view.owner(item) or "Somebody"
        size = f", {size_text(item.size_bytes)}" if item.size_bytes else ""
        text = f"{who} is done with {item.title}{size}."
        actions = [AttentionAction.DELETE, AttentionAction.KEEP]
    else:
        text = f'"{item.title}" wants to use medialab.'
        actions = [
            AttentionAction.APPROVE,
            AttentionAction.APPROVE_ADMIN,
            AttentionAction.REFUSE,
        ]
        if view.asker.is_from_discord:
            text, actions = f"{text} {_ON_THE_WEBSITE_TEXT}", []
    added_by = view.names.get(item.added_by.id) if item.added_by else None
    return item.model_copy(
        update={"text": text, "actions": actions, "admin": view.admin, "added_by": added_by}
    )


def _waiting_for(view: _View, item: AttentionItem) -> str:
    who = view.owner(item)
    if who is None:
        return f"{scoped_title(item)} is stuck."
    return f"{who} is waiting for {scoped_title(item)}."


def _held_text(view: _View, item: AttentionItem, job: PipelineJob) -> str:
    who = view.owner(item)
    waiting = f"{who} is waiting for {scoped_title(item)}. It" if who else scoped_title(item)
    why = (job.last_error or "").removeprefix(MAY_BE_WRONG_PREFIX)
    return (
        f"{waiting} was downloaded, but may be another show: {why}."
        f" The download is called {job.picked_name or job.release_name}."
    )


def _stuck(
    ctx: AppContext, view: _View, item: AttentionItem, job: PipelineJob
) -> tuple[str, list[AttentionAction]]:
    cause = _CAUSE_TEXT.get(item.cause) if item.cause else None
    if cause is None:
        cause = _OTHER_CAUSE_TEXT if job.torrent_hash else _NOT_STARTED_TEXT
    text = f"{_waiting_for(view, item)} {cause}"
    if is_held(job):
        text = _held_text(view, item, job)
    if not view.asker.is_admin:
        if is_with_admin(job, view.marks.get(item.id)):
            return f"{text} {admin_text(view.admin)}", []
        if is_held(job):
            return text, [*_HELD_ACTIONS, AttentionAction.ASK_ADMIN]
        waits = [AttentionAction.KEEP_WAITING] if _can_wait(item, job) else []
        return text, [AttentionAction.TRY_ANOTHER, *waits, AttentionAction.ASK_ADMIN]
    if is_held(job):
        return text, list(_HELD_ACTIONS)
    actions: list[AttentionAction] = []
    if can_try_another(job) or is_series_in_parts(ctx, job):
        actions.append(AttentionAction.TRY_ANOTHER)
    if job.tmdb_id and is_redoable(job):
        actions.append(AttentionAction.CHOOSE_VERSION)
    if _can_wait(item, job):
        actions.append(AttentionAction.KEEP_WAITING)
    elif job.torrent_hash and item.cause is not AttentionCause.TORRENT_GONE:
        # A download that is complete needs no other copy.
        first = 0 if item.cause in _PLACING_CAUSES or not actions else 1
        actions.insert(first, AttentionAction.TRY_AGAIN)
    return text, [*actions, AttentionAction.GIVE_UP]


def _can_wait(item: AttentionItem, job: PipelineJob) -> bool:
    return item.cause is AttentionCause.NOBODY_SHARES and job.torrent_hash is not None


def _over_limit(
    ctx: AppContext, view: _View, item: AttentionItem
) -> tuple[str, list[AttentionAction]]:
    who = view.owner(item) or "Somebody"
    is_listed = item.season is None and item.media_type is MediaType.SHOW
    size = size_text(item.size_bytes or 0)
    added = 0
    if item.added_by is not None and item.media_type is not None:
        added = ctx.store.bytes_added(item.added_by.id, item.media_type, item.tmdb_id)
    if is_listed and added:
        text = (
            f"{who} wants all of {name_of(item)}. {size_text(added)} was added,"
            f" and the next part is {size}."
        )
    else:
        text = f"{who} wants {scoped_title(item)}, {size}."
    if item.limit is LimitReason.DISK:
        text += " That would leave too little space on the disk."
    elif not (is_listed and added):
        text += " That is more than they may add without asking."
    if is_listed and added:
        return text, [AttentionAction.ADD_REST, AttentionAction.LEAVE]
    return text, [AttentionAction.ALLOW, AttentionAction.DECLINE]


def message_line(item: AttentionItem, owner: str | None) -> str:
    """What a message says about it. ``owner`` is left out when it is the reader's."""
    if item.kind is AttentionKind.NEW_PERSON:
        return f'"{item.title}" wants to use medialab.'
    if item.kind is AttentionKind.DONE_WITH:
        return f"{owner or 'Somebody'} is done with {item.title}."
    what = {
        AttentionKind.STUCK_DOWNLOAD: "is stuck",
        AttentionKind.MOVIE_STOPPED: "is stuck",
        AttentionKind.OVER_LIMIT: "is over the limit",
    }[item.kind]
    if item.cause is AttentionCause.MAY_BE_WRONG:
        what = "may be another show"
    line = f"{scoped_title(item)} {what}."
    return f"{owner} needs you: {line}" if owner else line

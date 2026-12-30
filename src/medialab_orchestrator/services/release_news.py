"""What is worth telling about the dates of a followed title: a first date, a
moved one, a season without one, that it is out, and that it was cancelled or
has ended. The notification centre shows all of it; Discord leaves out what
another message already says."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from medialab_contracts import (
    FollowLevel,
    NotificationKind,
    ReleaseKind,
    TitleEnding,
    WatchlistItem,
)

# A weekly show would drown the announcements in episodes.
_TOLD_KINDS = frozenset({ReleaseKind.CINEMA, ReleaseKind.HOME, ReleaseKind.SEASON_START})
# An older date that TMDB adds late is a correction, not news.
LATE_NEWS = timedelta(days=30)
_ENDING_TEXT = {
    TitleEnding.CANCELLED: "{title} was cancelled.",
    TitleEnding.ENDED: "{title} has ended.",
}
_ENDING_KIND = {
    TitleEnding.CANCELLED: NotificationKind.CANCELLED,
    TitleEnding.ENDED: NotificationKind.ENDED,
}

ReleaseKey = tuple[ReleaseKind, int | None, int | None]


@dataclass(frozen=True)
class Release:
    kind: ReleaseKind
    day: date
    season: int | None = None
    episode: int | None = None

    @property
    def key(self) -> ReleaseKey:
        return self.kind, self.season, self.episode


@dataclass(frozen=True)
class KnownRelease(Release):
    is_listed: bool = True
    was_out: bool = False
    """It was out when it was last listed."""


@dataclass(frozen=True)
class News:
    key: str
    """The same change has the same key, so it is told once."""
    kind: NotificationKind
    item: WatchlistItem
    text: str
    is_for_discord: bool = True


def _key(item: WatchlistItem, *parts: object) -> str:
    return ":".join(["news", item.media_type.value, str(item.tmdb_id), *map(str, parts)])


def level_of(item: WatchlistItem) -> FollowLevel:
    state = item.follow or item.movie
    return FollowLevel.of(state is not None and state.paused)


def news_of(
    item: WatchlistItem,
    releases: Sequence[Release],
    known: Mapping[ReleaseKey, KnownRelease],
    *,
    today: date,
    is_out: bool = False,
) -> list[News]:
    """``known`` is what the readings before this one found; ``is_out`` says that a
    movie can be had at home, so that it also plays is no news."""
    found = []
    for release in releases:
        if release.kind not in _TOLD_KINDS:
            continue
        before = known.get(release.key)
        if release.day <= today:
            was_out = before is not None and before.was_out
            if was_out or release.day < today - LATE_NEWS:
                continue
            change = _came_out(item, release, today, is_out=is_out)
        else:
            change = _new_date(item, release, before, today)
        if change is not None:
            kind, text = change
            state = "out" if release.day <= today else "due"
            number = release.season or ""
            found.append(
                News(
                    key=_key(item, release.kind.value, number, state, release.day, today),
                    kind=kind,
                    item=item,
                    text=text,
                    is_for_discord=(
                        kind is not NotificationKind.SEASON_STARTS or _has_updates_only(item)
                    ),
                )
            )
    return found


def announced_news(
    item: WatchlistItem,
    releases: Sequence[Release],
    seasons: Collection[int] | None,
    known_seasons: Collection[int] | None,
) -> list[News]:
    """Seasons that were not listed before and have no date; one with a date is
    told by that date. ``None`` for what was known: an older version did not look."""
    if seasons is None or known_seasons is None:
        return []
    dated = {release.season for release in releases if release.season is not None}
    return [
        News(
            key=_key(item, NotificationKind.ANNOUNCED.value, season),
            kind=NotificationKind.ANNOUNCED,
            item=item,
            text=f"{item.title}: season {season} was announced, no date yet.",
        )
        for season in sorted(set(seasons) - set(known_seasons) - dated)
    ]


def movie_out_news(
    item: WatchlistItem, out_since: date | None, *, was_out: bool, today: date
) -> list[News]:
    """Apart from its dates: a movie also counts as out some time after the cinema."""
    if out_since is None or was_out or out_since < today - LATE_NEWS:
        return []
    return [
        News(
            key=_key(item, "out", out_since, today),
            kind=NotificationKind.OUT_AT_HOME,
            item=item,
            text=f"{item.title} is out at home.",
            is_for_discord=_has_updates_only(item),
        )
    ]


def ending_news(
    item: WatchlistItem, ending: TitleEnding | None, before: TitleEnding | None, *, today: date
) -> list[News]:
    if ending is None or ending is before or before is TitleEnding.CANCELLED:
        return []
    return [
        News(
            key=_key(item, ending.value, today),
            kind=_ENDING_KIND[ending],
            item=item,
            text=_ENDING_TEXT[ending].format(title=item.title),
        )
    ]


type _Change = tuple[NotificationKind, str]


def _came_out(
    item: WatchlistItem, release: Release, today: date, *, is_out: bool
) -> _Change | None:
    if release.kind is ReleaseKind.SEASON_START:
        # With the day: the message may be delivered later.
        when = f"starts today, {_day(today, today)}" if release.day == today else "has started"
        return NotificationKind.SEASON_STARTS, f"{item.title}: season {release.season} {when}."
    if release.kind is ReleaseKind.CINEMA and not is_out:
        return NotificationKind.IN_CINEMAS, f"{item.title} is in cinemas now."
    return None


def _new_date(
    item: WatchlistItem, release: Release, before: KnownRelease | None, today: date
) -> _Change | None:
    day = _day(release.day, today)
    if before is None:
        return NotificationKind.DATE, _announced(item.title, release, day)
    if before.day == release.day:
        return None
    old = _day(before.day, today)
    if release.kind is ReleaseKind.SEASON_START:
        text = f"{item.title}: season {release.season} moved from {old} to {day}."
    else:
        where = "cinema" if release.kind is ReleaseKind.CINEMA else "at home"
        text = f"{item.title} moved from {old} to {day} ({where})."
    return NotificationKind.MOVED, text


def _announced(title: str, release: Release, day: str) -> str:
    if release.kind is ReleaseKind.SEASON_START:
        return f"{title}: season {release.season} starts {day}."
    if release.kind is ReleaseKind.CINEMA:
        return f"{title} is in cinemas from {day}."
    return f"{title} is out at home from {day}."


def _has_updates_only(item: WatchlistItem) -> bool:
    """A title that downloads by itself gets a message when it is ready to watch."""
    return level_of(item) is FollowLevel.UPDATES


def _day(day: date, today: date) -> str:
    text = f"{day.day} {day:%B}"
    return text if day.year == today.year else f"{text} {day.year}"

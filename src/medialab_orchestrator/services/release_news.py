"""What is worth telling about the dates of a followed title: a first date, a
moved one, that it was cancelled or has ended, and for a title with updates only, that it is out."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from medialab_contracts import FollowLevel, ReleaseKind, TitleEnding, WatchlistItem

# A weekly show would drown the announcements in episodes.
_TOLD_KINDS = frozenset({ReleaseKind.CINEMA, ReleaseKind.HOME, ReleaseKind.SEASON_START})
# An older date that TMDB adds late is a correction, not news.
LATE_NEWS = timedelta(days=30)
_ENDING_TEXT = {
    TitleEnding.CANCELLED: "{title} was cancelled.",
    TitleEnding.ENDED: "{title} has ended.",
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
    text: str


def level_of(item: WatchlistItem) -> FollowLevel:
    state = item.follow or item.movie
    return FollowLevel.of(state is not None and state.paused)


def news_of(
    item: WatchlistItem,
    releases: Sequence[Release],
    known: Mapping[ReleaseKey, KnownRelease],
    *,
    today: date,
) -> list[News]:
    """``known`` is what the readings before this one found."""
    found = []
    for release in releases:
        if release.kind not in _TOLD_KINDS:
            continue
        text = _change(item, release, known.get(release.key), today=today)
        if text is not None:
            number = release.season or ""
            key = f"news:{item.media_type.value}:{item.tmdb_id}:{release.kind.value}:{number}"
            state = "out" if release.day <= today else "due"
            found.append(News(key=f"{key}:{state}:{release.day}:{today}", text=text))
    return found


def movie_out_news(
    item: WatchlistItem, out_since: date | None, *, was_out: bool, today: date
) -> list[News]:
    """Apart from its dates: a movie also counts as out some time after the cinema."""
    if out_since is None or was_out or not _is_told_when_out(item, out_since, today):
        return []
    key = f"news:{item.media_type.value}:{item.tmdb_id}:out:{out_since}:{today}"
    return [News(key=key, text=f"{item.title} is out at home.")]


def ending_news(
    item: WatchlistItem, ending: TitleEnding | None, before: TitleEnding | None, *, today: date
) -> list[News]:
    if ending is None or ending is before or before is TitleEnding.CANCELLED:
        return []
    key = f"news:{item.media_type.value}:{item.tmdb_id}:{ending.value}:{today}"
    return [News(key=key, text=_ENDING_TEXT[ending].format(title=item.title))]


def _change(
    item: WatchlistItem,
    release: Release,
    before: KnownRelease | None,
    *,
    today: date,
) -> str | None:
    if release.day <= today:
        was_out = before is not None and before.was_out
        if release.kind is not ReleaseKind.SEASON_START or was_out:
            return None
        return _season_started(item, release, today)
    day = _day(release.day, today)
    if before is None:
        return _announced(item.title, release, day)
    if before.day == release.day:
        return None
    old = _day(before.day, today)
    if release.kind is ReleaseKind.SEASON_START:
        return f"{item.title}: season {release.season} moved from {old} to {day}."
    where = "cinema" if release.kind is ReleaseKind.CINEMA else "at home"
    return f"{item.title} moved from {old} to {day} ({where})."


def _announced(title: str, release: Release, day: str) -> str:
    if release.kind is ReleaseKind.SEASON_START:
        return f"{title}: season {release.season} starts {day}."
    if release.kind is ReleaseKind.CINEMA:
        return f"{title} is in cinemas from {day}."
    return f"{title} is out at home from {day}."


def _season_started(item: WatchlistItem, release: Release, today: date) -> str | None:
    if not _is_told_when_out(item, release.day, today):
        return None
    # With the day: the message may be delivered later.
    when = f"starts today, {_day(today, today)}" if release.day == today else "has started"
    return f"{item.title}: season {release.season} {when}."


def _is_told_when_out(item: WatchlistItem, day: date, today: date) -> bool:
    """A downloaded title has its own message."""
    return level_of(item) is FollowLevel.UPDATES and day >= today - LATE_NEWS


def _day(day: date, today: date) -> str:
    text = f"{day.day} {day:%B}"
    return text if day.year == today.year else f"{text} {day.year}"

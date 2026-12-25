"""Title and person pages: watchlist and library flags on a title, and a
person's credits filtered, sorted and sliced into one page."""

from __future__ import annotations

from medialab_contracts import (
    CreditKind,
    CreditSort,
    MediaType,
    PersonCredit,
    PersonCreditsPage,
    PersonDetail,
    TitleDetail,
)

from medialab_orchestrator.clients import JellyfinClient
from medialab_orchestrator.services.discover import (
    IN_LIBRARY_KEY,
    WatchlistMarks,
    library_tmdb_ids,
    watchlist_flags,
)
from medialab_orchestrator.store import WatchlistStore

MEDIA_TYPE_BY_KIND: dict[CreditKind, MediaType] = {
    CreditKind.MOVIE: MediaType.MOVIE,
    CreditKind.SHOW: MediaType.SHOW,
}
# Sorts above any real year, so undated (announced, unreleased) titles lead "newest".
UNDATED_SORT_YEAR = "9999"


def annotate_title(
    title: TitleDetail, *, watchlist: WatchlistMarks, in_library: set[int]
) -> TitleDetail:
    return title.model_copy(
        update={
            **watchlist_flags(watchlist, title.tmdb_id),
            IN_LIBRARY_KEY: title.tmdb_id in in_library,
        }
    )


def _sorted(credits: list[PersonCredit], sort: CreditSort) -> list[PersonCredit]:
    if sort is CreditSort.NEWEST:
        return sorted(
            credits, key=lambda c: (c.year or UNDATED_SORT_YEAR, c.popularity), reverse=True
        )
    # Guest appearances on long-running shows would otherwise lead the list.
    return sorted(credits, key=lambda c: (not c.guest, c.popularity, c.tmdb_id), reverse=True)


async def credits_page(
    person: PersonDetail,
    *,
    jellyfin: JellyfinClient,
    watchlist: WatchlistStore,
    page: int,
    page_size: int,
    sort: CreditSort,
    kind: CreditKind,
) -> PersonCreditsPage:
    """Filter by ``kind``, sort, slice page ``page`` (1-based), then badge only
    that slice: one best-effort library lookup and one watchlist read per
    media type on it."""
    wanted = MEDIA_TYPE_BY_KIND.get(kind)
    matching = [c for c in person.credits if wanted is None or c.media_type is wanted]
    start = (page - 1) * page_size
    shown = _sorted(matching, sort)[start : start + page_size]
    present = list(dict.fromkeys(c.media_type for c in shown))
    libraries = {media_type: await library_tmdb_ids(jellyfin, media_type) for media_type in present}
    marks = {media_type: watchlist.marks(media_type) for media_type in present}
    badged = [
        c.model_copy(
            update={
                **watchlist_flags(marks[c.media_type], c.tmdb_id),
                IN_LIBRARY_KEY: c.tmdb_id in libraries[c.media_type],
            }
        )
        for c in shown
    ]
    return PersonCreditsPage(
        **person.model_dump(exclude={"credits"}),
        credits=badged,
        total=len(matching),
        page=page,
        page_size=page_size,
        sort=sort,
        kind=kind,
    )

"""Title and person pages and people search (MickMarch/medialab#191)."""

from unittest.mock import AsyncMock

import pytest
from medialab_contracts import (
    LibraryTmdbIdsResponse,
    MediaType,
    PeopleSearchResponse,
    PersonCredit,
    PersonDetail,
    PersonHit,
    TitleDetail,
    WatchlistAddRequest,
    WatchlistKind,
)

from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.store import WatchlistStore

PERSON_ID = 31
TITLE_ID = 13


def _credit(
    tmdb_id: int, media_type: MediaType, year: str | None, popularity: float
) -> PersonCredit:
    return PersonCredit(
        media_type=media_type,
        tmdb_id=tmdb_id,
        title=f"t{tmdb_id}",
        year=year,
        popularity=popularity,
    )


CREDITS = [
    _credit(1, MediaType.MOVIE, "1994", 50.0),
    _credit(2, MediaType.MOVIE, "2024", 10.0),
    _credit(3, MediaType.SHOW, "2001", 30.0),
    _credit(4, MediaType.MOVIE, None, 5.0),
    *[_credit(100 + n, MediaType.MOVIE, "2010", 1.0 - n / 100) for n in range(20)],
]


@pytest.fixture
def person(torrent_client: AsyncMock) -> AsyncMock:
    torrent_client.person_detail.return_value = PersonDetail(
        person_id=PERSON_ID, name="Tom Hanks", credits=CREDITS
    )
    return torrent_client


@pytest.fixture
def library(jellyfin_client: AsyncMock) -> AsyncMock:
    def ids(media_type: MediaType) -> LibraryTmdbIdsResponse:
        found = [1] if media_type is MediaType.MOVIE else [3]
        return LibraryTmdbIdsResponse(media_type=media_type, tmdb_ids=found)

    jellyfin_client.library_tmdb_ids.side_effect = ids
    return jellyfin_client


class TestPersonPage:
    def test_default_is_first_ten_by_popularity(self, app_client, person, library):
        body = app_client.get(f"/api/v1/people/{PERSON_ID}").json()
        assert body["name"] == "Tom Hanks"
        assert body["page_size"] == 10
        assert body["total"] == len(CREDITS)
        ids = [c["tmdb_id"] for c in body["credits"]]
        assert len(ids) == 10
        assert ids[:3] == [1, 3, 2]

    def test_library_badge_per_media_type(self, app_client, person, library):
        credits = app_client.get(f"/api/v1/people/{PERSON_ID}").json()["credits"]
        flagged = {c["tmdb_id"] for c in credits if c["in_library"]}
        assert flagged == {1, 3}

    def test_watchlist_flags_on_credits(self, app_client, person, library, watchlist):
        watchlist.add(MediaType.SHOW, 3, WatchlistAddRequest(title="t3"))
        credits = app_client.get(f"/api/v1/people/{PERSON_ID}").json()["credits"]
        saved = {c["tmdb_id"]: c["watchlist_kind"] for c in credits if c["on_watchlist"]}
        assert saved == {3: WatchlistKind.SAVED.value}

    def test_guest_spots_sort_last_by_popularity(self, app_client, torrent_client, library):
        guest = _credit(9, MediaType.SHOW, "1990", 999.0).model_copy(update={"guest": True})
        torrent_client.person_detail.return_value = PersonDetail(
            person_id=PERSON_ID, name="Tom Hanks", credits=[guest, *CREDITS[:3]]
        )
        ids = [
            c["tmdb_id"] for c in app_client.get(f"/api/v1/people/{PERSON_ID}").json()["credits"]
        ]
        assert ids == [1, 3, 2, 9]

    def test_newest_puts_undated_first(self, app_client, person, library):
        body = app_client.get(f"/api/v1/people/{PERSON_ID}", params={"sort": "newest"}).json()
        assert [c["tmdb_id"] for c in body["credits"][:2]] == [4, 2]

    def test_kind_filters_and_total_follows(self, app_client, person, library):
        body = app_client.get(f"/api/v1/people/{PERSON_ID}", params={"kind": "show"}).json()
        assert [c["tmdb_id"] for c in body["credits"]] == [3]
        assert body["total"] == 1

    def test_second_page(self, app_client, person, library):
        params = {"page": 3, "page_size": 10}
        body = app_client.get(f"/api/v1/people/{PERSON_ID}", params=params).json()
        assert len(body["credits"]) == len(CREDITS) - 20
        assert body["page"] == 3

    def test_page_past_the_end_is_empty_with_total(self, app_client, person, library):
        body = app_client.get(f"/api/v1/people/{PERSON_ID}", params={"page": 9}).json()
        assert body["credits"] == []
        assert body["total"] == len(CREDITS)

    def test_page_size_outside_choices_is_422(self, app_client, person, library):
        resp = app_client.get(f"/api/v1/people/{PERSON_ID}", params={"page_size": 15})
        assert resp.status_code == 422

    def test_library_failure_still_renders(self, app_client, person, jellyfin_client):
        jellyfin_client.library_tmdb_ids.side_effect = RuntimeError("down")
        body = app_client.get(f"/api/v1/people/{PERSON_ID}").json()
        assert not any(c["in_library"] for c in body["credits"])

    def test_not_found_relays_404(self, app_client, torrent_client):
        torrent_client.person_detail.side_effect = AppException(
            status_code=404, code=ErrorCode.TMDB_NOT_FOUND, detail="gone"
        )
        resp = app_client.get(f"/api/v1/people/{PERSON_ID}")
        assert resp.status_code == 404
        assert resp.json()["code"] == ErrorCode.TMDB_NOT_FOUND.value


class TestTitlePage:
    def test_annotated_with_watchlist_and_library(
        self, app_client, torrent_client, library, watchlist: WatchlistStore
    ):
        torrent_client.title_detail.return_value = TitleDetail(
            media_type=MediaType.MOVIE, tmdb_id=1, imdb_id="tt0109830", title="Forrest Gump"
        )
        watchlist.add(MediaType.MOVIE, 1, WatchlistAddRequest(title="Forrest Gump"))
        body = app_client.get("/api/v1/titles/movie/1").json()
        assert body["in_library"] is True
        assert body["on_watchlist"] is True
        assert body["imdb_id"] == "tt0109830"
        assert body["watchlist_kind"] == WatchlistKind.SAVED.value
        torrent_client.title_detail.assert_awaited_once_with(MediaType.MOVIE, 1)

    def test_tmdb_down_relays_503(self, app_client, torrent_client):
        torrent_client.title_detail.side_effect = AppException(
            status_code=503, code=ErrorCode.TMDB_UNAVAILABLE, detail="down"
        )
        assert app_client.get(f"/api/v1/titles/show/{TITLE_ID}").status_code == 503


class TestPeopleSearch:
    def test_passes_through(self, app_client, torrent_client):
        torrent_client.search_people.return_value = PeopleSearchResponse(
            results=[PersonHit(person_id=PERSON_ID, name="Tom Hanks")],
            page=2,
            total_pages=3,
            total_results=41,
        )
        body = app_client.get("/api/v1/search/people", params={"query": "tom", "page": 2}).json()
        assert body["results"][0]["name"] == "Tom Hanks"
        torrent_client.search_people.assert_awaited_once_with("tom", 2)

    def test_empty_query_is_422(self, app_client, torrent_client):
        assert app_client.get("/api/v1/search/people", params={"query": ""}).status_code == 422


def test_routes_require_api_key(unauthed_client):
    for path in (
        f"/api/v1/people/{PERSON_ID}",
        "/api/v1/titles/movie/1",
        "/api/v1/search/people?query=a",
    ):
        assert unauthed_client.get(path).status_code == 403

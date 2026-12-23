"""Suggestions while typing, proxied with a limit of their own."""

from unittest.mock import AsyncMock

import httpx
import pytest
from medialab_contracts import MediaType, Suggestion, SuggestionsResponse, SuggestKind

from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

URL = "/api/v1/search/suggest"
SEARCHES_ALLOWED = 20


@pytest.fixture
def suggest(torrent_client) -> AsyncMock:
    found = Suggestion(media_type=MediaType.MOVIE, tmdb_id=95, name="Armageddon", year="1998")
    torrent_client.suggest = AsyncMock(return_value=SuggestionsResponse(suggestions=[found]))
    return torrent_client.suggest


def test_passes_on_what_was_typed_and_the_kind(app_client, suggest):
    body = app_client.get(URL, params={"query": "arma", "kind": "movies"}).json()
    assert body["suggestions"][0]["name"] == "Armageddon"
    suggest.assert_awaited_once_with("arma", SuggestKind.MOVIES)


@pytest.mark.parametrize("query", ["ar", "a" * 101])
def test_a_text_of_the_wrong_length_asks_nobody(app_client, suggest, query):
    assert app_client.get(URL, params={"query": query}).status_code == 422
    suggest.assert_not_awaited()


def test_typing_does_not_use_up_the_limit_of_searching(app_client, suggest):
    for _ in range(SEARCHES_ALLOWED + 5):
        assert app_client.get(URL, params={"query": "arma"}).status_code == 200


def test_needs_the_api_key(unauthed_client):
    assert unauthed_client.get(f"{URL}?query=arma").status_code == 403


async def test_the_client_asks_the_downloader():
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"suggestions": [{"tmdb_id": 1, "name": "Zendaya"}]})

    client = TorrentDownloaderClient()
    client._base_url = "http://downloader.test"
    client._transport = httpx.MockTransport(answer)
    found = await client.suggest("zend", SuggestKind.PEOPLE)
    assert found.suggestions[0].name == "Zendaya"
    assert asked[0].url.path == "/api/v1/search/tmdb/suggest"
    assert dict(asked[0].url.params) == {"query": "zend", "kind": "people"}

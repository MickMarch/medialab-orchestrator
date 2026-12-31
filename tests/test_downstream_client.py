"""DownstreamClient error relay: chosen downstream codes keep their status and code."""

from datetime import date

import pytest
from medialab_contracts import MediaType

from medialab_orchestrator.clients.base import relayed_error
from medialab_orchestrator.core.errors import ErrorCode

RELAYED = frozenset({ErrorCode.TMDB_UNAVAILABLE})
TMDB_BODY = {"status": "error", "code": "TMDB_UNAVAILABLE", "detail": "TMDB is unavailable."}


def test_relays_a_listed_code_with_the_downstream_status():
    error = relayed_error(503, TMDB_BODY, RELAYED)
    assert error is not None
    assert error.status_code == 503
    assert error.code is ErrorCode.TMDB_UNAVAILABLE
    assert error.detail == "TMDB is unavailable."


def test_ignores_an_unlisted_code():
    body = {"status": "error", "code": "INTERNAL_ERROR", "detail": "x"}
    assert relayed_error(500, body, RELAYED) is None


def test_ignores_an_unknown_code():
    body = {"status": "error", "code": "SOMETHING_NEW", "detail": "x"}
    assert relayed_error(500, body, RELAYED) is None


def test_ignores_a_non_error_body():
    assert relayed_error(503, "Service Unavailable", RELAYED) is None
    assert relayed_error(503, None, RELAYED) is None


def test_nothing_relayed_by_default():
    assert relayed_error(503, TMDB_BODY, frozenset()) is None


class TestHealthProbe:
    """``health()`` and the downloader's ``vpn_bound()`` never raise; a failed
    probe is simply no body, and no body is an unbound VPN."""

    @staticmethod
    def _client_with(handler):
        import httpx

        from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

        client = TorrentDownloaderClient()
        client._base_url = "http://downloader.test"
        client._transport = httpx.MockTransport(handler)
        return client

    @pytest.mark.asyncio
    async def test_health_returns_the_body_on_200(self):
        import httpx

        body = {"status": "online", "vpn_interface_bound": True}
        client = self._client_with(lambda request: httpx.Response(200, json=body))
        assert await client.health() == body
        assert await client.is_reachable() is True
        assert await client.vpn_bound() is True

    @pytest.mark.asyncio
    async def test_non_200_is_unreachable_and_unbound(self):
        import httpx

        client = self._client_with(lambda request: httpx.Response(503, json={"status": "down"}))
        assert await client.health() is None
        assert await client.is_reachable() is False
        assert await client.vpn_bound() is False

    @pytest.mark.asyncio
    async def test_transport_error_is_unreachable_and_unbound(self):
        import httpx

        def boom(request):
            raise httpx.ConnectError("refused", request=request)

        client = self._client_with(boom)
        assert await client.health() is None
        assert await client.is_reachable() is False
        assert await client.vpn_bound() is False

    @pytest.mark.asyncio
    async def test_missing_flag_is_unbound(self):
        import httpx

        client = self._client_with(lambda request: httpx.Response(200, json={"status": "online"}))
        assert await client.vpn_bound() is False


class TestDownloadRelay:
    """``download()`` keeps the downloader's retryable 503 so the UI can say
    "source unreachable, try again"; every other failure stays a 502."""

    @staticmethod
    def _client_with(handler):
        import httpx

        from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

        client = TorrentDownloaderClient()
        client._base_url = "http://downloader.test"
        client._transport = httpx.MockTransport(handler)
        return client

    @pytest.mark.asyncio
    async def test_source_unreachable_keeps_status_and_code(self):
        import httpx

        from medialab_orchestrator.core.errors import AppException

        body = {
            "status": "error",
            "code": "SOURCE_UNREACHABLE",
            "detail": "The source page could not be reached; the request can be retried.",
        }
        client = self._client_with(lambda request: httpx.Response(503, json=body))
        with pytest.raises(AppException) as excinfo:
            await client.download(
                source_url="https://x.test/page.html", media_type=MediaType.MOVIE, tmdb_id=1
            )
        assert excinfo.value.status_code == 503
        assert excinfo.value.code is ErrorCode.SOURCE_UNREACHABLE
        assert excinfo.value.detail == body["detail"]

    @pytest.mark.asyncio
    async def test_no_magnet_422_stays_downstream_unavailable(self):
        import httpx

        from medialab_orchestrator.core.errors import AppException

        body = {"status": "error", "code": "INVALID_INPUT", "detail": "no magnet"}
        client = self._client_with(lambda request: httpx.Response(422, json=body))
        with pytest.raises(AppException) as excinfo:
            await client.download(
                source_url="https://x.test/page.html", media_type=MediaType.MOVIE, tmdb_id=1
            )
        assert excinfo.value.status_code == 502
        assert excinfo.value.code is ErrorCode.DOWNSTREAM_UNAVAILABLE


class TestSearchProgressParams:
    @pytest.mark.asyncio
    async def test_sends_the_search_parameters(self):
        import httpx
        from medialab_contracts import TorrentSearchScope

        from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"state": "idle"})

        client = TorrentDownloaderClient()
        client._base_url = "http://downloader.test"
        client._transport = httpx.MockTransport(handler)
        scope = TorrentSearchScope(media_type=MediaType.SHOW, season=2, episode=5)

        await client.search_progress("the wire", scope, alt_query="wire")

        request = seen[0]
        assert request.url.path.endswith("/search/torrents/progress")
        assert dict(request.url.params) == {
            "query": "the wire",
            "media_type": "show",
            "alt_query": "wire",
            "season": "2",
            "episode": "5",
        }


def _recording(client_class, seen: list, body=None, status: int = 200):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if body is None:
            return httpx.Response(status)
        return httpx.Response(status, json=body)

    client = client_class()
    client._base_url = "http://worker.test"
    client._transport = httpx.MockTransport(handler)
    return client


class TestDownloaderRequestCalls:
    @pytest.mark.asyncio
    async def test_movie_pick_sends_movie_scope_and_no_season(self):
        from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

        seen: list = []
        client = _recording(TorrentDownloaderClient, seen, status=404, body={"code": "x"})
        result = await client.pick_torrent(
            "Heat 1995", media_type=MediaType.MOVIE, resolution="1080p", min_seeders=10
        )
        assert result is None
        assert dict(seen[0].url.params) == {
            "query": "Heat 1995",
            "media_type": "movie",
            "resolution": "1080p",
            "quality": "home",
            "min_seeders": "10",
        }

    @pytest.mark.asyncio
    async def test_season_pick_defaults_to_show(self):
        from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

        seen: list = []
        client = _recording(TorrentDownloaderClient, seen, body={"name": "x"})
        await client.pick_torrent(
            "Severance", season=1, resolution="1080p", tmdb_id=95396, aired=date(2022, 2, 18)
        )
        params = dict(seen[0].url.params)
        assert (params["tmdb_id"], params["aired"]) == ("95396", "2022-02-18")
        assert seen[0].extensions["timeout"]["read"] == 300
        assert (params["media_type"], params["season"]) == ("show", "1")


@pytest.mark.asyncio
async def test_search_torrents_sends_title_and_year_only_when_given():
    import httpx
    from medialab_contracts import TorrentSearchScope

    from medialab_orchestrator.clients.torrent_downloader import TorrentDownloaderClient

    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": {}})

    client = TorrentDownloaderClient()
    client._base_url = "http://downloader.test"
    client._transport = httpx.MockTransport(handler)
    scope = TorrentSearchScope(media_type=MediaType.SHOW)
    await client.search_torrents("Lost", scope)
    await client.search_torrents("Lost", scope, title="Lost", year=2004)
    assert seen == [
        {"query": "Lost", "media_type": "show"},
        {"query": "Lost", "media_type": "show", "title": "Lost", "year": "2004"},
    ]

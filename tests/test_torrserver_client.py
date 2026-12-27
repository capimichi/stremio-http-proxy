import asyncio
import base64
import json

import httpx

from stremio_http_proxy.client.torrserver_client import TorrServerClient


async def _handler(request: httpx.Request) -> httpx.Response:
    if request.method == "POST" and request.url.path == "/torrents":
        payload = await request.aread()
        return httpx.Response(200, content=payload, request=request)
    if request.method == "GET" and request.url.path == "/stream":
        return httpx.Response(200, request=request)
    return httpx.Response(404, request=request)


def test_add_and_get_status_returns_none_on_http_error():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request)

    transport = httpx.MockTransport(handler)
    client = TorrServerClient("http://localhost:8090", 20, transport=transport)

    result = asyncio.run(client.add_and_get_status("magnet:?xt=urn:btih:abc", timeout=15))

    assert result is None


def test_add_and_get_status_returns_none_on_connection_error():
    client = TorrServerClient("http://localhost:1", 5)

    result = asyncio.run(client.add_and_get_status("magnet:?xt=urn:btih:abc", timeout=2))

    assert result is None


def test_add_torrent_posts_expected_payload():
    transport = httpx.MockTransport(_handler)
    client = TorrServerClient("http://localhost:8090", 20, transport=transport)

    response = asyncio.run(
        client.add_torrent(
            "magnet:?xt=urn:btih:abc",
            title="Demo",
            poster="https://image.invalid/poster.jpg",
            category="movie",
        )
    )

    assert response["action"] == "add"
    assert response["link"].startswith("magnet:?xt=urn:btih:abc&tr=")
    assert "opentrackr.org" in response["link"]
    assert response["title"] == "Demo"
    assert response["poster"] == "https://image.invalid/poster.jpg"
    assert response["category"] == "movie"
    assert response["save_to_db"] is False


def test_add_torrent_preserves_existing_trackers():
    transport = httpx.MockTransport(_handler)
    client = TorrServerClient("http://localhost:8090", 20, transport=transport)

    magnet_with_tr = "magnet:?xt=urn:btih:abc&tr=udp%3A%2F%2Fcustom.tracker%3A6969"
    response = asyncio.run(
        client.add_torrent(
            magnet_with_tr,
            title="Demo",
        )
    )

    assert response["link"] == magnet_with_tr


def test_enrich_link_adds_trackers_to_bare_infohash():
    raw_hash = "0123456789abcdef0123456789abcdef01234567"
    enriched = TorrServerClient.enrich_link(raw_hash)
    assert enriched.startswith(f"magnet:?xt=urn:btih:{raw_hash}&tr=")
    assert "opentrackr.org" in enriched


def test_enrich_link_ignores_non_torrent_link():
    http_link = "https://example.com/video.mp4"
    assert TorrServerClient.enrich_link(http_link) == http_link
    assert TorrServerClient.enrich_link("") == ""


def test_preload_hits_stream_endpoint_with_preload_flag():
    captured: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)
    client = TorrServerClient("http://localhost:8090", 20, transport=transport)

    asyncio.run(client.preload("abc123", title="Demo", category="tv", index=18))

    assert captured["link"] == "abc123"
    assert captured["preload"] == "true"
    assert captured["title"] == "Demo"
    assert captured["category"] == "tv"
    assert captured["index"] == "18"


def test_build_play_url_uses_torrserver_stream_endpoint():
    client = TorrServerClient("http://localhost:8090", 20)

    url = client.build_play_url("magnet:?xt=urn:btih:abc", title="Demo", category="movie", index=18)

    assert url.startswith("http://localhost:8090/stream?")
    assert "play=true" in url
    assert "title=Demo" in url
    assert "category=movie" in url
    assert "index=18" in url


def test_add_torrent_uses_basic_auth_when_configured():
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={}, request=request)

    transport = httpx.MockTransport(handler)
    client = TorrServerClient(
        "http://localhost:8090",
        20,
        basic_auth_user="demo",
        basic_auth_password="secret",
        transport=transport,
    )

    asyncio.run(client.add_torrent("magnet:?xt=urn:btih:abc"))

    expected = "Basic " + base64.b64encode(b"demo:secret").decode()
    assert captured["authorization"] == expected


def test_torrserver_client_uses_internal_base_url_for_api_and_download_url():
    captured_requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(str(request.url))
        return httpx.Response(200, json={}, request=request)

    transport = httpx.MockTransport(handler)
    client = TorrServerClient(
        "https://torrserver.example.com",
        20,
        transport=transport,
        internal_base_url="http://torrserver:8090",
    )

    # Public play URL uses base_url
    play_url = client.build_play_url("magnet:?xt=urn:btih:abc", title="Demo", index=1)
    assert play_url.startswith("https://torrserver.example.com/stream?")

    # Internal download URL uses internal_base_url
    download_url = client.build_download_url("magnet:?xt=urn:btih:abc", title="Demo", index=1)
    assert download_url.startswith("http://torrserver:8090/stream?")

    # API calls use internal_base_url
    asyncio.run(client.add_torrent("magnet:?xt=urn:btih:abc"))
    asyncio.run(client.preload("magnet:?xt=urn:btih:abc", index=1))
    asyncio.run(client.add_and_get_status("magnet:?xt=urn:btih:abc"))

    assert captured_requests[0].startswith("http://torrserver:8090/torrents")
    assert captured_requests[1].startswith("http://torrserver:8090/stream")
    assert captured_requests[2].startswith("http://torrserver:8090/torrents")


def test_build_stream_url_ignores_zero_or_negative_index():
    client = TorrServerClient("http://localhost:8090", 20)

    url_zero = client.build_play_url("magnet:?xt=urn:btih:abc", index=0)
    assert "index=" not in url_zero

    url_positive = client.build_play_url("magnet:?xt=urn:btih:abc", index=5)
    assert "index=5" in url_positive


def test_get_torrent_status_posts_read_only_action_get():
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(await request.aread())
        return httpx.Response(
            200,
            json={"hash": "abc", "file_stats": [{"id": 1, "path": "Show.S01E01.mkv"}]},
            request=request,
        )

    client = TorrServerClient("http://localhost:8090", 20, transport=httpx.MockTransport(handler))

    result = asyncio.run(client.get_torrent_status("magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", timeout=2))

    assert captured["payload"] == {"action": "get", "hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
    assert result["file_stats"] == [{"id": 1, "path": "Show.S01E01.mkv"}]


def test_get_torrent_status_returns_none_when_torrent_is_unknown():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, request=request)

    client = TorrServerClient("http://localhost:8090", 20, transport=httpx.MockTransport(handler))

    assert asyncio.run(client.get_torrent_status("magnet:?xt=urn:btih:abc")) is None


def test_get_torrent_status_returns_none_without_infohash():
    client = TorrServerClient("http://localhost:8090", 20)

    assert asyncio.run(client.get_torrent_status("https://example.com/stream.m3u8")) is None

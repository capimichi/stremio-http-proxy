import logging
from unittest.mock import AsyncMock, patch
import httpx
import pytest

from stremio_http_proxy.client.upstream_cached_client import UpstreamCachedClient
from stremio_http_proxy.client.upstream_client import UpstreamClient


@pytest.mark.asyncio
async def test_upstream_cached_client_inherits_upstream_client():
    cache_manager = AsyncMock()
    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )
    assert isinstance(client, UpstreamClient)


@pytest.mark.asyncio
async def test_upstream_cached_client_cache_hit():
    cache_manager = AsyncMock()
    cache_manager.get.return_value = {"streams": [{"title": "Cached Stream"}]}

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )

    with patch.object(UpstreamClient, "get_json") as mock_super_get:
        res = await client.get_json("/stream/movie/tt12345.json")
        assert res == {"streams": [{"title": "Cached Stream"}]}
        cache_manager.get.assert_awaited_once_with("upstream:stream/movie/tt12345.json")
        mock_super_get.assert_not_called()


@pytest.mark.asyncio
async def test_upstream_cached_client_cache_miss_and_store():
    cache_manager = AsyncMock()
    cache_manager.get.return_value = None

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
        cache_ttl_seconds=86400,
    )

    upstream_data = {"streams": [{"url": "https://example.com/live.m3u8", "title": "Live Stream"}]}

    with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
        mock_super_get.return_value = upstream_data
        res = await client.get_json("/stream/series/tt12345:1:2.json")

        assert res == upstream_data
        mock_super_get.assert_awaited_once_with("/stream/series/tt12345:1:2.json", query_params=None)
        cache_manager.get.assert_awaited_once_with("upstream:stream/series/tt12345:1:2.json")
        cache_manager.set.assert_awaited_once_with(
            "upstream:stream/series/tt12345:1:2.json",
            upstream_data,
            ttl_seconds=86400,
        )


@pytest.mark.asyncio
async def test_upstream_cached_client_bypasses_non_stream_paths():
    cache_manager = AsyncMock()

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )

    manifest_data = {"id": "org.example.addon", "name": "Test Addon"}

    with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
        mock_super_get.return_value = manifest_data
        res = await client.get_json("/manifest.json")

        assert res == manifest_data
        cache_manager.get.assert_not_called()
        cache_manager.set.assert_not_called()


@pytest.mark.asyncio
async def test_upstream_cached_client_does_not_cache_error_card_payload(caplog, monkeypatch):
    cache_manager = AsyncMock()
    cache_manager.get.return_value = None

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )
    # Alembic's logging.fileConfig (run by DefaultContainer tests) disables
    # existing loggers; re-enable this one so caplog can observe the warning.
    monkeypatch.setattr(client.logger, "disabled", False)

    error_payload = {
        "streams": [
            {
                "name": "[❌] Il Corsaro Viola",
                "description": "502 - Bad Gateway",
                "externalUrl": "https://github.com/Viren070/AIOStreams",
                "streamData": {"type": "error"},
            }
        ]
    }

    with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
        mock_super_get.return_value = error_payload
        with caplog.at_level(logging.WARNING, logger="stremio_http_proxy.client.upstream_cached_client"):
            res = await client.get_json("/stream/series/tt0149460:1:3.json")

    assert res == error_payload
    cache_manager.set.assert_not_called()
    assert "upstream:stream/series/tt0149460:1:3.json" in caplog.text


@pytest.mark.asyncio
async def test_upstream_cached_client_does_not_cache_error_card_with_video_url():
    cache_manager = AsyncMock()
    cache_manager.get.return_value = None

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )

    payload = {"streams": [{"url": "https://cdn.example/error.mp4", "streamData": {"type": "error"}}]}

    with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
        mock_super_get.return_value = payload
        res = await client.get_json("/stream/movie/tt99.json")

    assert res == payload
    cache_manager.set.assert_not_called()


@pytest.mark.asyncio
async def test_upstream_cached_client_does_not_cache_placeholder_only_or_empty_payload():
    cache_manager = AsyncMock()
    cache_manager.get.return_value = None

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )

    payloads = [
        {"streams": [{"externalUrl": "https://donate.example"}]},
        {"streams": []},
        {"streams": [{"title": "x"}]},
    ]

    for payload in payloads:
        with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
            mock_super_get.return_value = payload
            res = await client.get_json("/stream/movie/tt1.json")

        assert res == payload

    cache_manager.set.assert_not_called()


@pytest.mark.asyncio
async def test_upstream_cached_client_caches_payload_with_mixed_streams():
    cache_manager = AsyncMock()
    cache_manager.get.return_value = None

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
        cache_ttl_seconds=3600,
    )

    payload = {
        "streams": [
            {"name": "error", "externalUrl": "https://github.com/Viren070/AIOStreams", "streamData": {"type": "error"}},
            {"infoHash": "a" * 40},
        ]
    }

    with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
        mock_super_get.return_value = payload
        res = await client.get_json("/stream/movie/tt2.json")

    assert res == payload
    cache_manager.set.assert_awaited_once_with("upstream:stream/movie/tt2.json", payload, ttl_seconds=3600)


@pytest.mark.asyncio
async def test_upstream_cached_client_bypasses_cacheability_check_for_non_stream_paths():
    cache_manager = AsyncMock()

    client = UpstreamCachedClient(
        base_url="http://upstream.local",
        timeout_seconds=10,
        cache_manager=cache_manager,
    )

    meta_data = {"meta": {"id": "tt123", "name": "Demo"}}

    with patch.object(UpstreamClient, "get_json", new_callable=AsyncMock) as mock_super_get:
        mock_super_get.return_value = meta_data
        res = await client.get_json("/meta/tt123.json")

    assert res == meta_data
    cache_manager.get.assert_not_called()
    cache_manager.set.assert_not_called()

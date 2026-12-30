import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from stremio_http_proxy.client.qbittorrent_client import QbittorrentClient, QbittorrentError


def _client(handler, **kw):
    return QbittorrentClient("http://qb:8080", "admin", "pw", 5, transport=httpx.MockTransport(handler), **kw)


def _login_ok(request):
    return httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=abc; path=/"})


def test_login_accepts_204_no_content_with_sid_cookie():
    seen = []

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            seen.append("login")
            return httpx.Response(204, headers={"set-cookie": "SID=abc; path=/"})
        return httpx.Response(200, json=[])

    assert asyncio.run(_client(handler).get_torrents()) == []
    assert seen == ["login"]


def test_login_accepts_qbt_sid_port_cookie_and_sends_it_back():
    sent = []

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(204, headers={"set-cookie": "QBT_SID_8080=xyz789; path=/; HttpOnly"})
        sent.append(request.headers.get("cookie", ""))
        return httpx.Response(200, json=[])

    assert asyncio.run(_client(handler).get_torrents()) == []
    assert sent == ["QBT_SID_8080=xyz789"]


def test_403_relogin_updates_qbt_sid_port_cookie():
    state = {"logins": 0, "info": 0}
    seen = []

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            state["logins"] += 1
            return httpx.Response(204, headers={"set-cookie": f"QBT_SID_8080=abc{state['logins']}; path=/"})
        state["info"] += 1
        seen.append(request.headers.get("cookie", ""))
        if state["info"] == 1:
            return httpx.Response(403)
        return httpx.Response(200, json=[])

    assert asyncio.run(_client(handler).get_torrents()) == []
    assert state["logins"] == 2
    assert "QBT_SID_8080=abc2" in seen[-1]


def test_login_rejects_200_without_ok_body_or_sid():
    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Fails.", headers={"set-cookie": "SID=abc; path=/"})
        return httpx.Response(200, json=[])

    with pytest.raises(QbittorrentError):
        asyncio.run(_client(handler).get_torrents())


def test_get_torrent_parses_fields_and_tags():
    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return _login_ok(request)
        assert request.url.path == "/api/v2/torrents/info"
        assert request.url.params.get("hashes") == "a" * 40
        assert request.headers["referer"] == "http://qb:8080/"
        return httpx.Response(200, json=[{
            "hash": "a" * 40, "infohash_v1": "A" * 40, "name": "Show", "state": "stalledDL",
            "progress": 0.5, "downloaded": 50, "size": 100, "total_size": 100, "dlspeed": 10,
            "save_path": "/downloads/stremio-proxy", "download_path": "/downloads/incomplete",
            "content_path": "/downloads/incomplete/Show", "category": "stremio-proxy",
            "tags": "stremio-proxy:owned, sp-g:stremio-proxy:x-123", "has_metadata": True,
            "completion_on": -1, "added_on": 1, "last_activity": 2,
        }])

    torrent = asyncio.run(_client(handler).get_torrent("a" * 40))
    assert torrent.state.is_downloading_activity()
    assert torrent.tags == ["stremio-proxy:owned", "sp-g:stremio-proxy:x-123"]
    assert torrent.match_key == "a" * 40


def test_add_torrent_magnet_form_and_stopped():
    captured = {}

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return _login_ok(request)
        captured.update(parse_qs(request.content.decode()))
        return httpx.Response(200, text="Ok.")

    asyncio.run(_client(handler).add_torrent(
        link="magnet:?xt=urn:btih:" + "a" * 40, category="stremio-proxy",
        tags=["stremio-proxy:owned"], save_path="/downloads/stremio-proxy", stopped=True,
    ))
    assert captured["stopped"] == ["true"]
    assert captured["category"] == ["stremio-proxy"]
    assert captured["savepath"] == ["/downloads/stremio-proxy"]
    assert captured["autoTMM"] == ["false"]
    assert captured["contentLayout"] == ["Original"]
    assert captured["tags"] == ["stremio-proxy:owned"]
    assert captured["urls"][0].startswith("magnet:")


def test_add_torrent_file_multipart_and_fails_body():
    seen = {}

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return _login_ok(request)
        seen["content_type"] = request.headers["content-type"]
        seen["body"] = request.content
        return httpx.Response(200, text="Fails.")

    with pytest.raises(QbittorrentError):
        asyncio.run(_client(handler).add_torrent(
            torrent_bytes=b"d8:announce", category="stremio-proxy", tags=[], save_path=None,
        ))
    assert seen["content_type"].startswith("multipart/form-data")
    assert b'filename="file.torrent"' in seen["body"]


def test_file_prio_joins_ids_sorted():
    captured = {}

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return _login_ok(request)
        captured.update(parse_qs(request.content.decode()))
        return httpx.Response(200, text="Ok.")

    asyncio.run(_client(handler).set_file_priorities("h", [3, 0, 2], 1))
    assert captured["id"] == ["0|2|3"]
    assert captured["priority"] == ["1"]


def test_file_prio_empty_list_is_noop():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return _login_ok(request)

    asyncio.run(_client(handler).set_file_priorities("h", [], 0))
    assert calls == []


def test_reauthenticates_once_on_403_then_backoff():
    logins = []
    info_calls = []

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            logins.append(1)
            return _login_ok(request)
        info_calls.append(request.headers.get("cookie"))
        if len(info_calls) == 1:
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, json=[])

    client = _client(handler)
    assert asyncio.run(client.get_torrents()) == []
    assert len(logins) == 2

    # always 403 -> login fails, backoff blocks a second login
    logins2 = []

    def handler2(request):
        if request.url.path == "/api/v2/auth/login":
            logins2.append(1)
            return httpx.Response(200, text="Fails.")
        return httpx.Response(403, text="Forbidden")

    client2 = _client(handler2)
    with pytest.raises(QbittorrentError):
        asyncio.run(client2.get_torrents())
    with pytest.raises(QbittorrentError):
        asyncio.run(client2.get_torrents())
    assert len(logins2) == 1


def test_reauth_retry_carries_new_sid_cookie():
    logins = []
    seen = []

    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            logins.append(1)
            sid = "abc" if len(logins) == 1 else "abc2"
            return httpx.Response(200, text="Ok.", headers={"set-cookie": f"SID={sid}; path=/"})
        seen.append(request.headers.get("cookie"))
        if len(seen) == 1:
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, json=[])

    client = _client(handler)
    assert asyncio.run(client.get_torrents()) == []
    assert "SID=abc2" in seen[1]


def test_fresh_client_per_call_no_loop_coupling():
    def handler(request):
        if request.url.path == "/api/v2/auth/login":
            return _login_ok(request)
        return httpx.Response(200, json=[])

    client = _client(handler)
    assert asyncio.run(client.get_torrents()) == []
    assert asyncio.run(client.get_torrents()) == []


def test_configured_false_raises():
    client = QbittorrentClient("", "admin", "pw")
    assert client.configured is False
    with pytest.raises(QbittorrentError):
        asyncio.run(client.get_torrents())


def test_ensure_category_ignores_only_already_exists():
    def make(status, text):
        def handler(request):
            if request.url.path == "/api/v2/auth/login":
                return _login_ok(request)
            return httpx.Response(status, text=text)
        return handler

    asyncio.run(_client(make(409, "Category 'x' already exists")).ensure_category("x"))
    # Conflict is recognised from the HTTP status, whatever the body text
    asyncio.run(_client(make(409, "Conflict")).ensure_category("x"))
    with pytest.raises(QbittorrentError):
        asyncio.run(_client(make(500, "already exists")).ensure_category("x"))
    with pytest.raises(QbittorrentError):
        asyncio.run(_client(make(403, "Forbidden")).ensure_category("x"))

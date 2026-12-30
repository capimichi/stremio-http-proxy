from stremio_http_proxy.enum.upstream_stream_type_enum import UpstreamStreamTypeEnum
from stremio_http_proxy.helper.stream_payload_helper import (
    extract_torrent_link,
    has_playable_target,
    is_cacheable_stream_payload,
    is_error_card,
)
from stremio_http_proxy.service.stream_rewrite_service import StreamRewriteService


ERROR_CARD = {
    "name": "[❌] Il Corsaro Viola",
    "description": "502 - Bad Gateway",
    "externalUrl": "https://github.com/Viren070/AIOStreams",
    "streamData": {"type": "error"},
}


def test_upstream_stream_type_enum_from_str():
    assert UpstreamStreamTypeEnum.from_str("error") is UpstreamStreamTypeEnum.ERROR
    assert UpstreamStreamTypeEnum.from_str(" ERROR ") is UpstreamStreamTypeEnum.ERROR
    assert UpstreamStreamTypeEnum.from_str("movie") is None
    assert UpstreamStreamTypeEnum.from_str(None) is None
    assert UpstreamStreamTypeEnum.from_str(123) is None


def test_is_error_card():
    assert is_error_card(ERROR_CARD) is True
    assert is_error_card({"streamData": "not-a-dict"}) is False
    assert is_error_card({"streamData": {"type": "other"}}) is False
    assert is_error_card({"url": "https://example.com/x"}) is False


def test_has_playable_target_rejects_error_and_placeholder_cards():
    assert has_playable_target(ERROR_CARD) is False
    assert has_playable_target({"url": "https://cdn.example/error.mp4", "streamData": {"type": "error"}}) is False
    assert has_playable_target({"externalUrl": "https://donate.example"}) is False


def test_has_playable_target_accepts_playable_streams():
    assert has_playable_target({"url": "https://example.com/x.mkv"}) is True
    assert has_playable_target({"ytId": "abc123"}) is True
    assert has_playable_target({"magnetUrl": "magnet:?xt=urn:btih:" + "a" * 40}) is True
    assert has_playable_target({"infoHash": "a" * 40}) is True
    assert has_playable_target({"url": "https://example.com/file.torrent"}) is True
    # unknown streamData kinds do not hide a playable stream
    assert has_playable_target({"url": "https://example.com/x.mkv", "streamData": {"type": "movie"}}) is True


def test_extract_torrent_link_moved_helper():
    assert extract_torrent_link({"infoHash": "a" * 40}) == "a" * 40
    assert extract_torrent_link({"url": "https://example.com/file.torrent"}) == "https://example.com/file.torrent"
    assert extract_torrent_link({"url": "https://example.com/x.mkv"}) is None


def test_is_cacheable_stream_payload():
    assert is_cacheable_stream_payload(ERROR_CARD) is False  # not a payload with streams list
    assert is_cacheable_stream_payload({"streams": "nope"}) is False
    assert is_cacheable_stream_payload({"streams": []}) is False
    assert is_cacheable_stream_payload({"streams": [ERROR_CARD]}) is False
    assert is_cacheable_stream_payload({"streams": [{"externalUrl": "https://donate.example"}]}) is False
    assert is_cacheable_stream_payload({"streams": [{"title": "x"}]}) is False
    assert is_cacheable_stream_payload({"streams": [ERROR_CARD, {"infoHash": "a" * 40}]}) is True
    assert is_cacheable_stream_payload({"streams": [{"url": "https://example.com/x.mkv"}]}) is True


def test_stream_rewrite_service_delegates_has_playable_target():
    service = StreamRewriteService("http://localhost:8691", None)
    assert service._has_playable_target(ERROR_CARD) is False
    assert service._has_playable_target({"url": "https://example.com/x.mkv"}) is True

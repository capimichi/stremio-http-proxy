from urllib.parse import urlparse

from stremio_http_proxy.enum.upstream_stream_type_enum import UpstreamStreamTypeEnum
from stremio_http_proxy.helper.hash_helper import extract_infohash


def is_error_card(stream: dict) -> bool:
    stream_data = stream.get("streamData")
    if not isinstance(stream_data, dict):
        return False
    return UpstreamStreamTypeEnum.from_str(stream_data.get("type")) is UpstreamStreamTypeEnum.ERROR


def is_torrent_url(value: str) -> bool:
    if not value.startswith(("http://", "https://")):
        return False
    return urlparse(value).path.endswith(".torrent")


def extract_torrent_link(stream: dict) -> str | None:
    candidates = [
        stream.get("magnetUrl"),
        stream.get("magnet"),
        stream.get("infoHash"),
        stream.get("externalUrl"),
        stream.get("url"),
    ]
    behavior_hints = stream.get("behaviorHints")
    if isinstance(behavior_hints, dict):
        candidates.append(behavior_hints.get("magnet"))
        proxy_headers = behavior_hints.get("proxyHeaders")
        if isinstance(proxy_headers, dict):
            request_headers = proxy_headers.get("request")
            if isinstance(request_headers, dict):
                candidates.append(request_headers.get("x-infohash"))

    for candidate in candidates:
        if isinstance(candidate, str):
            candidate = candidate.strip()
            if candidate.startswith("magnet:"):
                return candidate
            if is_torrent_url(candidate):
                return candidate
        infohash = extract_infohash(candidate)
        if infohash:
            return infohash
    return None


def has_playable_target(stream: dict) -> bool:
    if is_error_card(stream):
        return False
    if extract_torrent_link(stream):
        return True
    # externalUrl alone is a link to open in a browser, not a playable
    # stream: upstream addons use it for donation/ads placeholder cards.
    for key in ("url", "ytId"):
        value = stream.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def is_cacheable_stream_payload(payload: dict) -> bool:
    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams:
        return False
    return any(isinstance(stream, dict) and has_playable_target(stream) for stream in streams)

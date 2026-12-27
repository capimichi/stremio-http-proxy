import base64
import binascii
import hashlib
import re
from urllib.parse import parse_qs, urlparse

_HEX_INFOHASH_RE = re.compile(r"[0-9a-fA-F]{40}")
_BASE32_INFOHASH_RE = re.compile(r"[A-Za-z2-7]{32}")


def hash_url(url: str) -> str:
    return hashlib.sha1(url.strip().encode("utf-8")).hexdigest().lower()


def normalize_infohash(value: str) -> str:
    return value.lower().strip()


def _parse_infohash(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = raw.strip()
    if _HEX_INFOHASH_RE.fullmatch(candidate):
        return candidate.lower()
    if _BASE32_INFOHASH_RE.fullmatch(candidate):
        try:
            decoded = base64.b32decode(candidate.upper())
        except (binascii.Error, ValueError):
            return None
        return decoded.hex()
    return None


def extract_infohash(value: str | None) -> str | None:
    if not value:
        return None

    text = value.strip()
    if text.startswith("magnet:"):
        parsed = urlparse(text)
        xt_values = parse_qs(parsed.query).get("xt", [])
        for xt_value in xt_values:
            prefix = "urn:btih:"
            if xt_value.startswith(prefix):
                return _parse_infohash(xt_value[len(prefix):])
        return None

    marker = "btih:"
    if marker in text:
        return _parse_infohash(text.split(marker, 1)[1].split("&", 1)[0])

    return _parse_infohash(text)

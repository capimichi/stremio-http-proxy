import base64

from stremio_http_proxy.helper.hash_helper import extract_infohash, normalize_infohash


def test_extract_infohash_accepts_40_char_hex_and_normalizes_case():
    value = "ABCDEF1234567890ABCDEF1234567890ABCDEF12"
    assert extract_infohash(value) == value.lower()
    assert extract_infohash(f"magnet:?xt=urn:btih:{value}") == value.lower()


def test_extract_infohash_decodes_32_char_base32_to_hex():
    raw = bytes.fromhex("abcdef1234567890abcdef1234567890abcdef12")
    encoded = base64.b32encode(raw).decode("ascii")
    assert extract_infohash(encoded) == raw.hex()
    assert extract_infohash(f"magnet:?xt=urn:btih:{encoded}") == raw.hex()


def test_extract_infohash_rejects_path_traversal_and_invalid_values():
    assert extract_infohash("../../../../../../etc") is None
    assert extract_infohash("magnet:?xt=urn:btih:../../../../../../etc") is None
    assert extract_infohash("magnet:?xt=urn:btih:abc") is None
    assert extract_infohash("0" * 32 + "8") is None
    assert extract_infohash("0" * 32) is None
    assert extract_infohash("1" * 32) is None


def test_normalize_infohash_lowercases_and_strips():
    assert normalize_infohash("  ABCDEF ") == "abcdef"

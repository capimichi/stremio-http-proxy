import pytest

from stremio_http_proxy.helper.content_id_helper import normalize_content_id


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("tt0149460:1:3", "tt0149460:1:3"),
        ("series:tt0149460:1:3", "tt0149460:1:3"),
        ("tt0111161", "tt0111161"),
        ("movie:tt0111161", "tt0111161"),
        ("  series:tt0149460:1:3  ", "tt0149460:1:3"),
        ("tt123:5", "tt123:5"),
        ("series:tt123:5", "tt123:5"),
        (None, None),
        ("", None),
        ("   ", None),
        ("series:", None),
    ],
)
def test_normalize_content_id(raw, expected):
    assert normalize_content_id(raw) == expected

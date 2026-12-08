import logging
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from injector import inject

from stremio_http_proxy.helper.hash_helper import extract_infohash

DEFAULT_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker.bittor.pw:1337/announce",
    "udp://public.popcorn-tracker.org:6969/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://open.demonii.com:1337/announce",
]

class TorrServerClient:
    @inject
    def __init__(
        self,
        base_url: str,
        timeout_seconds: int,
        basic_auth_user: str | None = None,
        basic_auth_password: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        internal_base_url: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.internal_base_url = (internal_base_url or base_url).rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.basic_auth_user = basic_auth_user
        self.basic_auth_password = basic_auth_password
        self.auth = httpx.BasicAuth(basic_auth_user, basic_auth_password or "") if basic_auth_user else None
        self.transport = transport
        self.logger = logging.getLogger(__name__)

    @classmethod
    def enrich_link(cls, link: str) -> str:
        if not link:
            return link
        text = link.strip()
        if text.startswith("magnet:?"):
            parsed = urlparse(text)
            query_params = parse_qs(parsed.query)
            if query_params.get("tr"):
                return text
            trackers_query = urlencode([("tr", tr) for tr in DEFAULT_TRACKERS])
            delimiter = "&" if parsed.query else ""
            return f"{text}{delimiter}{trackers_query}"

        infohash = extract_infohash(text)
        if infohash and len(text) in (32, 40):
            trackers_query = urlencode([("tr", tr) for tr in DEFAULT_TRACKERS])
            return f"magnet:?xt=urn:btih:{infohash}&{trackers_query}"

        return text

    async def get_torrent_status(self, link: str, timeout: float | None = None) -> dict | None:
        # Read-only status lookup: unlike "add" it does not create or touch the
        # torrent, so it is safe to call on every playback request.
        infohash = extract_infohash(link)
        if not infohash:
            return None
        payload = {"action": "get", "hash": infohash}
        try:
            async with httpx.AsyncClient(
                base_url=self.internal_base_url,
                timeout=timeout or self.timeout_seconds,
                auth=self.auth,
                transport=self.transport,
            ) as client:
                response = await client.post("/torrents", json=payload)
                if response.status_code >= 400:
                    return None
                return response.json() if response.content else None
        except Exception:
            return None

    async def add_and_get_status(self, link: str, timeout: float | None = None) -> dict | None:
        link = self.enrich_link(link)
        payload = {"action": "add", "link": link, "save_to_db": False}
        try:
            async with httpx.AsyncClient(
                base_url=self.internal_base_url,
                timeout=timeout or self.timeout_seconds,
                auth=self.auth,
                transport=self.transport,
            ) as client:
                response = await client.post("/torrents", json=payload)
                if response.status_code >= 400:
                    return None
                return response.json() if response.content else {}
        except Exception:
            return None

    async def add_torrent(
        self,
        link: str,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
    ) -> dict:
        link = self.enrich_link(link)
        payload = {
            "action": "add",
            "link": link,
            "save_to_db": False,
        }
        payload.update(self._metadata(title, poster, category))
        async with httpx.AsyncClient(
            base_url=self.internal_base_url,
            timeout=self.timeout_seconds,
            auth=self.auth,
            transport=self.transport,
        ) as client:
            response = await client.post("/torrents", json=payload)
            response.raise_for_status()
            return response.json() if response.content else {}

    async def preload(
        self,
        link: str,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
        index: int | None = None,
    ) -> None:
        link = self.enrich_link(link)
        params = {
            "link": link,
            "preload": "true",
        }
        params.update(self._metadata(title, poster, category))
        if index is not None and index > 0:
            params["index"] = str(index)
        async with httpx.AsyncClient(
            base_url=self.internal_base_url,
            timeout=self.timeout_seconds,
            auth=self.auth,
            transport=self.transport,
        ) as client:
            response = await client.get("/stream", params=params)
            response.raise_for_status()

    def build_download_url(
        self,
        link: str,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
        index: int | None = None,
    ) -> str:
        return self._build_stream_url(self.internal_base_url, link, title, poster, category, index)

    def build_play_url(
        self,
        link: str,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
        index: int | None = None,
    ) -> str:
        return self._build_stream_url(self.base_url, link, title, poster, category, index)

    def _build_stream_url(
        self,
        base_url: str,
        link: str,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
        index: int | None = None,
    ) -> str:
        parsed = urlparse(base_url)
        if self.basic_auth_user and not parsed.username:
            user = self.basic_auth_user
            pwd = self.basic_auth_password or ""
            netloc = f"{user}:{pwd}@{parsed.netloc}"
            base_url = parsed._replace(netloc=netloc).geturl()
        link = self.enrich_link(link)
        params = {
            "link": link,
            "play": "true",
        }
        params.update(self._metadata(title, poster, category))
        if index is not None and index > 0:
            params["index"] = str(index)
        return f"{base_url}/stream?{urlencode(params)}"

    def _metadata(
        self,
        title: str | None = None,
        poster: str | None = None,
        category: str | None = None,
    ) -> dict[str, str]:
        metadata: dict[str, str] = {}
        if title:
            metadata["title"] = title
        if poster:
            metadata["poster"] = poster
        if category:
            metadata["category"] = category
        return metadata

import time
from contextlib import asynccontextmanager

import httpx

from stremio_http_proxy.model.qbittorrent_file import QbittorrentFile
from stremio_http_proxy.model.qbittorrent_torrent import QbittorrentTorrent

LOGIN_BACKOFF_SECONDS = 300.0


class QbittorrentError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class QbittorrentClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout_seconds: int = 15,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.username = username or ""
        self.password = password or ""
        self.timeout_seconds = timeout_seconds
        self.transport = transport
        # Plain string, not a shared httpx client: the instance is reused across
        # asyncio.run() loops of Celery tasks, and a client bound to a closed
        # loop raises "Event loop is closed".
        self._sid: str | None = None
        self._login_blocked_until: float = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.username)

    def _sid_cookie_name(self) -> str:
        # qBittorrent names the session cookie SID, or QBT_SID_<port> since 5.x
        # (e.g. QBT_SID_8080 on port 8080).
        try:
            port = httpx.URL(self.base_url).port
        except Exception:
            port = None
        return f"QBT_SID_{port}" if port else "SID"

    def _extract_sid(self, cookies) -> str | None:
        return cookies.get("SID") or cookies.get(self._sid_cookie_name())

    @asynccontextmanager
    async def _session(self):
        cookies = {self._sid_cookie_name(): self._sid} if self._sid else None
        client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Referer": f"{self.base_url}/"},
            timeout=self.timeout_seconds,
            transport=self.transport,
            cookies=cookies,
        )
        try:
            yield client
        finally:
            await client.aclose()

    async def _login(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/api/v2/auth/login",
            data={"username": self.username, "password": self.password},
        )
        sid = self._extract_sid(response.cookies)
        # qBittorrent 4.x/5.0-5.2 answer 200 "Ok."; 5.3+ answers 204 No Content
        # without a body. The SID cookie is the reliable success signal.
        body_ok = response.status_code == 204 or (
            response.status_code == 200 and response.text.strip() == "Ok."
        )
        if not body_ok or not sid:
            self._login_blocked_until = time.time() + LOGIN_BACKOFF_SECONDS
            self._sid = None
            raise QbittorrentError("login qBittorrent fallito")
        self._sid = sid
        self._login_blocked_until = 0.0

    async def _ensure_login(self, client: httpx.AsyncClient) -> None:
        if self._sid is not None:
            return
        if time.time() < self._login_blocked_until:
            raise QbittorrentError("qBittorrent login in backoff")
        await self._login(client)

    async def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        if not self.configured:
            raise QbittorrentError("QBITTORRENT_URL/USER non configurati")
        async with self._session() as client:
            await self._ensure_login(client)
            response = await client.request(method, path, **kwargs)
            if response.status_code == 403:
                self._sid = None
                client.cookies.clear()
                if time.time() < self._login_blocked_until:
                    raise QbittorrentError("qBittorrent login in backoff")
                await self._login(client)
                client.cookies.set(self._sid_cookie_name(), self._sid)
                response = await client.request(method, path, **kwargs)
                if response.status_code == 403:
                    self._sid = None
                    self._login_blocked_until = time.time() + LOGIN_BACKOFF_SECONDS
                    raise QbittorrentError(f"{method} {path} -> 403 dopo re-login")
            if response.status_code >= 400:
                raise QbittorrentError(
                    f"{method} {path} -> {response.status_code}: {response.text[:200]}",
                    status_code=response.status_code,
                )
            return response

    async def add_torrent(
        self,
        *,
        link: str | None = None,
        torrent_bytes: bytes | None = None,
        category: str,
        tags: list[str],
        save_path: str | None,
        stopped: bool = True,
    ) -> None:
        data = {
            "category": category,
            "tags": ",".join(tags),
            "savepath": save_path or "",
            "autoTMM": "false",
            "stopped": "true" if stopped else "false",
            "contentLayout": "Original",
        }
        if torrent_bytes is not None:
            files = {"torrents": ("file.torrent", torrent_bytes, "application/x-bittorrent")}
            response = await self._call("POST", "/api/v2/torrents/add", data=data, files=files)
        else:
            form = dict(data)
            form["urls"] = link or ""
            response = await self._call("POST", "/api/v2/torrents/add", data=form)
        if response.text.strip() == "Fails.":
            raise QbittorrentError("torrents/add ha risposto Fails.")

    async def ensure_category(self, category: str, save_path: str | None = None) -> None:
        try:
            await self._call(
                "POST",
                "/api/v2/torrents/createCategory",
                data={"category": category, "savePath": save_path or ""},
            )
        except QbittorrentError as exc:
            if exc.status_code == 409:
                return
            raise

    async def get_torrents(
        self,
        *,
        hashes: list[str] | None = None,
        category: str | None = None,
        tag: str | None = None,
    ) -> list[QbittorrentTorrent]:
        params: dict = {}
        if hashes:
            params["hashes"] = "|".join(hashes)
        if category:
            params["category"] = category
        if tag:
            params["tag"] = tag
        response = await self._call("GET", "/api/v2/torrents/info", params=params)
        return [QbittorrentTorrent.from_api(item) for item in response.json()]

    async def get_torrent(self, torrent_hash: str) -> QbittorrentTorrent | None:
        torrents = await self.get_torrents(hashes=[torrent_hash])
        return torrents[0] if torrents else None

    async def get_files(self, torrent_hash: str) -> list[QbittorrentFile]:
        response = await self._call("GET", "/api/v2/torrents/files", params={"hash": torrent_hash})
        return [
            QbittorrentFile(
                index=int(item.get("index", i)),
                name=item.get("name") or "",
                size=int(item.get("size") or 0),
                progress=float(item.get("progress") or 0.0),
                priority=int(item.get("priority") or 0),
            )
            for i, item in enumerate(response.json() or [])
        ]

    async def set_file_priorities(self, torrent_hash: str, file_indexes: list[int], priority: int) -> None:
        if not file_indexes:
            return
        await self._call(
            "POST",
            "/api/v2/torrents/filePrio",
            data={
                "hash": torrent_hash,
                "id": "|".join(str(index) for index in sorted(file_indexes)),
                "priority": str(priority),
            },
        )

    async def start(self, torrent_hash: str) -> None:
        await self._call("POST", "/api/v2/torrents/start", data={"hashes": torrent_hash})

    async def stop(self, torrent_hash: str) -> None:
        await self._call("POST", "/api/v2/torrents/stop", data={"hashes": torrent_hash})

    async def delete(self, torrent_hash: str, delete_files: bool = True) -> None:
        await self._call(
            "POST",
            "/api/v2/torrents/delete",
            data={"hashes": torrent_hash, "deleteFiles": "true" if delete_files else "false"},
        )

    async def add_tags(self, torrent_hash: str, tags: list[str]) -> None:
        joined = ",".join(tags)
        try:
            await self._call("POST", "/api/v2/torrents/createTags", data={"tags": joined})
        except QbittorrentError:
            pass
        await self._call("POST", "/api/v2/torrents/addTags", data={"hashes": torrent_hash, "tags": joined})

    async def remove_tags(self, torrent_hash: str, tags: list[str]) -> None:
        await self._call(
            "POST",
            "/api/v2/torrents/removeTags",
            data={"hashes": torrent_hash, "tags": ",".join(tags)},
        )

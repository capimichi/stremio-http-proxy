from pydantic import BaseModel

from stremio_http_proxy.enum.qbittorrent_state_enum import QbittorrentStateEnum


class QbittorrentTorrent(BaseModel):
    hash: str
    infohash_v1: str = ""
    name: str = ""
    state: QbittorrentStateEnum
    progress: float = 0.0
    downloaded: int = 0
    size: int = 0
    total_size: int = -1
    dlspeed: int = 0
    save_path: str = ""
    download_path: str = ""
    content_path: str = ""
    category: str = ""
    tags: list[str] = []
    has_metadata: bool = True
    completion_on: int = -1
    added_on: int = 0
    last_activity: int = 0

    @property
    def match_key(self) -> str:
        return (self.infohash_v1 or self.hash).lower()

    @classmethod
    def from_api(cls, raw: dict) -> "QbittorrentTorrent":
        tags_raw = raw.get("tags") or ""
        if isinstance(tags_raw, str):
            tags = [tag.strip() for tag in tags_raw.split(",") if tag.strip()]
        else:
            tags = [str(tag) for tag in tags_raw]
        return cls(
            hash=str(raw.get("hash") or "").lower(),
            infohash_v1=str(raw.get("infohash_v1") or "").lower(),
            name=raw.get("name") or "",
            state=QbittorrentStateEnum.from_state(raw.get("state")),
            progress=float(raw.get("progress") or 0.0),
            downloaded=int(raw.get("downloaded") or 0),
            size=int(raw.get("size") or 0),
            total_size=int(raw.get("total_size") if raw.get("total_size") is not None else -1),
            dlspeed=int(raw.get("dlspeed") or 0),
            save_path=raw.get("save_path") or "",
            download_path=raw.get("download_path") or "",
            content_path=raw.get("content_path") or "",
            category=raw.get("category") or "",
            tags=tags,
            has_metadata=bool(raw.get("has_metadata", True)),
            completion_on=int(raw.get("completion_on") or -1),
            added_on=int(raw.get("added_on") or 0),
            last_activity=int(raw.get("last_activity") or 0),
        )

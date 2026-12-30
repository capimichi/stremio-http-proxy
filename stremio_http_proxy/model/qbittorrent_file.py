from pydantic import BaseModel


class QbittorrentFile(BaseModel):
    index: int
    name: str
    size: int
    progress: float = 0.0
    priority: int = 0

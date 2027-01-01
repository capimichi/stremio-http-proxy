from pydantic import BaseModel


class TorrentTimings(BaseModel):
    """Timeouts and racing targets for TorrentDownloadService (built by the container)."""

    stall_seconds: int = 600
    metadata_timeout_seconds: int = 300
    metadata_wait_seconds: int = 5
    orphan_grace_seconds: int = 600
    race_target: int = 1

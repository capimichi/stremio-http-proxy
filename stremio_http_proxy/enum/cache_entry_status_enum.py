from enum import StrEnum


class CacheEntryStatusEnum(StrEnum):
    MISSING = "missing"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    OPTIMIZING = "optimizing"
    READY = "ready"
    FAILED = "failed"
    DELETED = "deleted"
    CANCELLED = "cancelled"


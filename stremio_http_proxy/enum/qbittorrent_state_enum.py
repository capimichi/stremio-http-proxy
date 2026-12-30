from enum import StrEnum


class QbittorrentStateEnum(StrEnum):
    STOPPED = "stopped"
    META = "meta"
    QUEUED = "queued"
    CHECKING = "checking"
    DOWNLOADING = "downloading"
    STALLED = "stalled"
    MOVING = "moving"
    SEEDING = "seeding"
    ERROR = "error"
    UNKNOWN = "unknown"

    @classmethod
    def from_state(cls, raw: str | None) -> "QbittorrentStateEnum":
        value = (raw or "").strip()
        mapping = {
            "stoppedDL": cls.STOPPED,
            "stoppedUP": cls.STOPPED,
            "pausedDL": cls.STOPPED,
            "pausedUP": cls.SEEDING,
            "metaDL": cls.META,
            "queuedDL": cls.QUEUED,
            "queuedUP": cls.QUEUED,
            "checkingDL": cls.CHECKING,
            "checkingUP": cls.CHECKING,
            "checkingResumeData": cls.CHECKING,
            "allocating": cls.CHECKING,
            "downloading": cls.DOWNLOADING,
            "forcedDL": cls.DOWNLOADING,
            "stalledDL": cls.STALLED,
            "moving": cls.MOVING,
            "stalledUP": cls.SEEDING,
            "uploading": cls.SEEDING,
            "forcedUP": cls.SEEDING,
            "error": cls.ERROR,
            "missingFiles": cls.ERROR,
        }
        return mapping.get(value, cls.UNKNOWN)

    def is_stopped(self) -> bool:
        return self == self.STOPPED

    def is_meta_pending(self) -> bool:
        return self == self.META

    def is_healthy_waiting(self) -> bool:
        return self in (self.QUEUED, self.CHECKING, self.META)

    def is_downloading_activity(self) -> bool:
        return self in (self.DOWNLOADING, self.STALLED, self.UNKNOWN)

    def is_error(self) -> bool:
        return self == self.ERROR

    def is_seeding(self) -> bool:
        return self == self.SEEDING

    def is_moving(self) -> bool:
        return self == self.MOVING

from enum import StrEnum


class FileMatchStrategyEnum(StrEnum):
    FILENAME_EXACT = "filename_exact"
    FILENAME_NORMALIZED = "filename_normalized"
    FILENAME_PARTIAL = "filename_partial"
    SIZE_MATCH = "size_match"
    EPISODE = "episode"
    SINGLE_VIDEO = "single_video"
    UNRESOLVED = "unresolved"

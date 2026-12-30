from enum import StrEnum


class UpstreamStreamTypeEnum(StrEnum):
    ERROR = "error"

    @classmethod
    def from_str(cls, value: object) -> "UpstreamStreamTypeEnum | None":
        if not isinstance(value, str):
            return None
        normalized = value.strip().lower()
        for member in cls:
            if member.value == normalized:
                return member
        return None

from pydantic import BaseModel, Field

from stremio_http_proxy.enum.file_match_strategy_enum import FileMatchStrategyEnum


class ScoredFile(BaseModel):
    file_id: int
    path: str
    length: int | None = None
    score: int
    strategy: FileMatchStrategyEnum
    reasons: list[str] = Field(default_factory=list)

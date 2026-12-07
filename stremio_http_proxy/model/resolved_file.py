from pydantic import BaseModel

from stremio_http_proxy.enum.file_match_strategy_enum import FileMatchStrategyEnum


class ResolvedFile(BaseModel):
    file_id: int
    path: str
    length: int | None = None
    score: int
    strategy: FileMatchStrategyEnum

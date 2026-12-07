from pydantic import BaseModel


class FileTarget(BaseModel):
    file_index: int | None = None
    filename: str | None = None
    video_size: int | None = None
    content_id: str | None = None
    content_type: str | None = None

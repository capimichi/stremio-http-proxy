import re

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from injector import inject

from stremio_http_proxy.helper.media_type_helper import detect_media_type
from stremio_http_proxy.service.cache_service import CacheService
from stremio_http_proxy.service.cache_token_service import CacheTokenService


class CacheController:
    @inject
    def __init__(self, cache_service: CacheService, cache_token_service: CacheTokenService):
        self.cache_service = cache_service
        self.cache_token_service = cache_token_service
        self.router = APIRouter(tags=["Cache"])
        self._register_routes()

    def _register_routes(self) -> None:
        self.router.add_api_route("/cache/{infohash}/{index}", self.serve, methods=["GET", "HEAD"])

    async def serve(self, infohash: str, index: int, expires: int = Query(), token: str = Query()) -> FileResponse:
        if not self.cache_token_service.is_valid(infohash, index, expires, token):
            raise HTTPException(status_code=403, detail="Invalid cache token")
        if not re.fullmatch(r"[0-9a-f]{40}", infohash):
            raise HTTPException(status_code=404, detail="Cached file not found")

        file_path = self.cache_service.get_cached_file_path(infohash, index)
        if file_path is None:
            raise HTTPException(status_code=404, detail="Cached file not found")

        media_type, ext = detect_media_type(file_path)
        return FileResponse(
            file_path,
            media_type=media_type,
            filename=f"video.{ext}",
            content_disposition_type="inline",
        )

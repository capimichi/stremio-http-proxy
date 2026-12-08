from urllib.parse import urlencode, urlparse
import os

from injector import inject

from stremio_http_proxy.enum.optimize_media_target_enum import OptimizeMediaTargetEnum
from stremio_http_proxy.helper.format_helper import format_bytes
from stremio_http_proxy.helper.hash_helper import extract_infohash, normalize_infohash
from stremio_http_proxy.manager.cache_manager import CacheManager
from stremio_http_proxy.service.torrent_health_service import TorrentHealthService


class StreamRewriteService:
    CACHED_NAME_PREFIX = "🔥 "
    HEALTHY_NAME_PREFIX = "✅ "

    @inject
    def __init__(
        self,
        public_base_url: str,
        cache_manager: CacheManager,
        cache_enabled: bool = True,
        torrent_health_service: TorrentHealthService | None = None,
        torrserver_health_check_enabled: bool = False,
        torrserver_health_check_timeout: int = 15,
        optimize_media_target: OptimizeMediaTargetEnum = OptimizeMediaTargetEnum.COMPATIBLE,
    ):
        self.public_base_url = public_base_url.rstrip("/")
        self.cache_manager = cache_manager
        self.cache_enabled = cache_enabled
        self.torrent_health_service = torrent_health_service
        self.torrserver_health_check_enabled = torrserver_health_check_enabled
        self.torrserver_health_check_timeout = torrserver_health_check_timeout
        self.optimize_media_target = optimize_media_target

    async def rewrite(
        self,
        payload: dict,
        category: str | None = None,
        content_type: str | None = None,
        content_id: str | None = None,
    ) -> dict:
        streams = payload.get("streams")
        if not isinstance(streams, list):
            return payload

        rewritten_streams = []
        link_to_entries: dict[str, list[dict]] = {}
        seen_cached_keys: set[tuple[str, int | None]] = set()

        for stream in streams:
            if not isinstance(stream, dict):
                rewritten_streams.append(stream)
                continue
            if not self._has_playable_target(stream):
                # Some upstream addons inject placeholder cards (donation
                # requests, ads) that have neither a URL nor an infohash and
                # therefore cannot be played. Hide them from Stremio.
                continue
            torrent_link = self._extract_torrent_link(stream)
            if torrent_link is None:
                updated = dict(stream)
                raw_url = updated.get("url")
                if isinstance(raw_url, str) and raw_url.startswith(("http://", "https://")):
                    title = self._extract_title(updated)
                    poster = self._extract_poster(updated)
                    index = self._extract_index(updated)
                    filename = self._extract_filename(updated)
                    video_size = self._extract_video_size(updated)
                    self._mark_cached_if_ready(updated, raw_url, index, content_id)
                    is_cached = bool(isinstance(updated.get("_meta"), dict) and updated["_meta"].get("cached"))
                    effective_http_index = (
                        updated["_meta"].get("cache_index")
                        if isinstance(updated.get("_meta"), dict) and updated["_meta"].get("cache_index") is not None
                        else index
                    )
                    updated["url"] = self._build_playback_url(
                        raw_url,
                        title,
                        poster,
                        category,
                        effective_http_index,
                        content_type,
                        content_id,
                        is_cached=is_cached,
                        filename=filename,
                        video_size=video_size,
                    )

                if isinstance(updated.get("_meta"), dict):
                    m_hash = updated["_meta"].get("infohash")
                    m_idx = updated["_meta"].get("cache_index")
                    if m_hash:
                        seen_cached_keys.add((normalize_infohash(m_hash), m_idx))

                rewritten_streams.append(updated)
                continue
            updated = dict(stream)
            title = self._extract_title(updated)
            poster = self._extract_poster(updated)
            index = self._extract_index(updated)
            filename = self._extract_filename(updated)
            video_size = self._extract_video_size(updated)
            self._mark_cached_if_ready(updated, torrent_link, index, content_id)
            is_cached = bool(isinstance(updated.get("_meta"), dict) and updated["_meta"].get("cached"))
            effective_index = (
                updated["_meta"].get("cache_index")
                if isinstance(updated.get("_meta"), dict) and updated["_meta"].get("cache_index") is not None
                else index
            )
            raw_infohash = extract_infohash(torrent_link)
            if raw_infohash:
                norm_hash = normalize_infohash(raw_infohash)
                seen_cached_keys.add((norm_hash, index))
                seen_cached_keys.add((norm_hash, effective_index))
                raw_idx = updated.get("fileIdx") if updated.get("fileIdx") is not None else updated.get("fileIndex")
                if isinstance(raw_idx, int):
                    seen_cached_keys.add((norm_hash, raw_idx))
            if isinstance(updated.get("_meta"), dict):
                m_hash = updated["_meta"].get("infohash")
                m_idx = updated["_meta"].get("cache_index")
                if m_hash:
                    seen_cached_keys.add((normalize_infohash(m_hash), m_idx))

            updated["url"] = self._build_playback_url(
                torrent_link,
                title,
                poster,
                category,
                effective_index,
                content_type,
                content_id,
                is_cached=is_cached,
                filename=filename,
                video_size=video_size,
            )
            rewritten_streams.append(updated)
            link_to_entries.setdefault(torrent_link, []).append(updated)

        if self.torrserver_health_check_enabled and self.torrent_health_service:
            non_cached_links = [
                link
                for link, entries in link_to_entries.items()
                if not any(
                    isinstance(e.get("_meta"), dict) and e["_meta"].get("cached")
                    for e in entries
                )
            ]
            if non_cached_links:
                health_map = await self.torrent_health_service.check_batch(
                    non_cached_links[:10],
                    timeout=self.torrserver_health_check_timeout,
                )
                for link, (playable, seeders) in health_map.items():
                    for entry in link_to_entries.get(link, []):
                        if playable:
                            self._mark_healthy(entry)
                        if seeders is not None:
                            meta = entry.get("_meta")
                            if not isinstance(meta, dict):
                                meta = {}
                            updated_meta = dict(meta)
                            updated_meta["seeders"] = seeders
                            entry["_meta"] = updated_meta

        # Inject missing ready cached streams for this content_id
        if self.cache_enabled and content_id and hasattr(self.cache_manager, "get_ready_entries_by_content"):
            ready_entries = self.cache_manager.get_ready_entries_by_content(content_id)
            for entry in ready_entries:
                entry_hash = normalize_infohash(entry.infohash) if entry.infohash else ""
                if (entry_hash, entry.cache_index) in seen_cached_keys or (entry_hash, None) in seen_cached_keys:
                    continue
                formatted_sz = format_bytes(entry.size_bytes)
                syn_title = f"{entry.title or 'Video'}\n💾 {formatted_sz}" if formatted_sz != "N/A" else (entry.title or "Video")
                syn_link = entry.source_link or f"magnet:?xt=urn:btih:{entry.infohash}"
                is_web_ready = self._is_web_ready(entry_hash, entry.cache_index)
                syn_stream = {
                    "name": f"{self.CACHED_NAME_PREFIX}[Cache Locale]",
                    "title": syn_title,
                    "url": self._build_playback_url(
                        link=syn_link,
                        title=entry.title,
                        poster=entry.poster,
                        category=category,
                        index=entry.cache_index,
                        content_type=content_type,
                        content_id=content_id,
                        is_cached=True,
                    ),
                    "behaviorHints": {
                        "notWebReady": not is_web_ready,
                    },
                    "_meta": {
                        "cached": True,
                        "infohash": entry.infohash,
                        "cache_index": entry.cache_index,
                    },
                }
                rewritten_streams.append(syn_stream)
                seen_cached_keys.add((entry_hash, entry.cache_index))

        # Prioritize cached streams at the very top, preserving relative order of other streams
        rewritten_streams.sort(
            key=lambda s: 1 if (isinstance(s.get("_meta"), dict) and s["_meta"].get("cached")) else 0,
            reverse=True,
        )

        updated_payload = dict(payload)
        updated_payload["streams"] = rewritten_streams
        return updated_payload

    def _is_web_ready(self, infohash: str | None, index: int | None) -> bool:
        if self.optimize_media_target == OptimizeMediaTargetEnum.WEB_READY_MP4:
            return True
        if not infohash:
            return False
        if self.optimize_media_target == OptimizeMediaTargetEnum.COMPATIBLE:
            if self.cache_manager and hasattr(self.cache_manager, "is_ready"):
                cache_key = f"{infohash}:{index if index is not None else 0}"
                if self.cache_manager.is_ready(cache_key):
                    return True
            if hasattr(self.cache_manager, "_media_path"):
                try:
                    media_path = self.cache_manager._media_path(infohash, index or 0)
                    if media_path and media_path.exists():
                        return True
                except Exception:
                    pass
            return False
        try:
            if hasattr(self.cache_manager, "_media_path"):
                media_path = self.cache_manager._media_path(infohash, index or 0)
                if media_path and media_path.exists():
                    from stremio_http_proxy.helper.media_type_helper import detect_media_type
                    _, ext = detect_media_type(media_path)
                    return ext in ("mp4", "webm")
        except Exception:
            pass
        return False

    def _extract_infohash_from_stream(self, stream: dict) -> str | None:
        link = self._extract_torrent_link(stream)
        if link is None:
            return None
        infohash = extract_infohash(link)
        if infohash:
            return normalize_infohash(infohash)
        return None

    def _parse_content_id(self, content_id: str | None) -> tuple[str | None, int | None, int | None]:
        if not content_id:
            return None, None, None
        parts = content_id.split(":")
        imdb_id = parts[0]
        if not imdb_id.startswith("tt"):
            return None, None, None
        season = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        episode = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
        return imdb_id, season, episode

    def _mark_healthy(self, stream: dict) -> None:
        name = stream.get("name")
        if not isinstance(name, str) or not name.strip():
            stream["name"] = self.HEALTHY_NAME_PREFIX.strip()
            return
        if name.startswith(self.CACHED_NAME_PREFIX):
            rest = name[len(self.CACHED_NAME_PREFIX) :]
            stream["name"] = f"{self.CACHED_NAME_PREFIX}{self.HEALTHY_NAME_PREFIX}{rest}"
        elif not name.startswith(self.HEALTHY_NAME_PREFIX):
            stream["name"] = f"{self.HEALTHY_NAME_PREFIX}{name}"

    def _mark_cached_if_ready(
        self,
        stream: dict,
        torrent_link: str,
        index: int | None,
        content_id: str | None = None,
    ) -> None:
        if not self.cache_enabled:
            return

        infohash = extract_infohash(torrent_link)
        normalized = normalize_infohash(infohash) if infohash else None

        # Content lookup first: the legacy (fileIdx + 1) key can point at the
        # wrong file when the torrent's native order differs from TorrServer's.
        is_ready = False
        cache_index = None
        if normalized and content_id and hasattr(self.cache_manager, "get_ready_entry_by_content"):
            entry = self.cache_manager.get_ready_entry_by_content(normalized, content_id)
            if entry is not None and isinstance(getattr(entry, "cache_index", None), int):
                is_ready = True
                cache_index = entry.cache_index

        if not is_ready:
            cache_key = (
                self.cache_manager.build_cache_key(torrent_link, index)
                if index is not None or normalized is None
                else None
            )
            if cache_key is not None and self.cache_manager.is_ready(cache_key):
                is_ready = True
                if hasattr(self.cache_manager, "parse_cache_key"):
                    _, cache_index = self.cache_manager.parse_cache_key(cache_key)

        if not is_ready and normalized and content_id and self.cache_manager.is_content_ready(normalized, content_id):
            is_ready = True

        if not is_ready:
            return

        meta = stream.get("_meta")
        if not isinstance(meta, dict):
            meta = {}
        updated_meta = dict(meta)
        updated_meta["cached"] = True
        if cache_index is not None:
            updated_meta["cache_index"] = cache_index
        stream["_meta"] = updated_meta

        name = stream.get("name")
        if isinstance(name, str) and name.strip() and not name.startswith(self.CACHED_NAME_PREFIX):
            stream["name"] = f"{self.CACHED_NAME_PREFIX}{name}"

        effective_hash = normalized or (infohash if infohash else None)
        effective_idx = cache_index if cache_index is not None else index
        is_web_ready = self._is_web_ready(effective_hash, effective_idx)

        if "behaviorHints" in stream and isinstance(stream["behaviorHints"], dict):
            updated_bh = dict(stream["behaviorHints"])
            if is_web_ready:
                updated_bh["notWebReady"] = False
            else:
                if "notWebReady" not in updated_bh:
                    updated_bh["notWebReady"] = True
            stream["behaviorHints"] = updated_bh
        else:
            stream["behaviorHints"] = {"notWebReady": not is_web_ready}

    def extract_download_candidates(self, payload: dict) -> list[dict[str, str | int | None]]:
        streams = payload.get("streams")
        if not isinstance(streams, list):
            return []

        candidates = []
        excluded_extensions = {".srt", ".txt", ".nfo", ".jpg", ".png", ".jpeg", ".pdf", ".zip", ".rar", ".html"}
        for stream in streams:
            if not isinstance(stream, dict):
                continue

            # Exclude known non-video file extensions from candidate list
            filename = None
            behavior_hints = stream.get("behaviorHints")
            if isinstance(behavior_hints, dict):
                filename = behavior_hints.get("filename")
            
            if not filename:
                filename = stream.get("title") or stream.get("description")
                
            if isinstance(filename, str):
                name_to_check = filename.split("\n")[0].strip()
                _, ext = os.path.splitext(name_to_check.lower())
                if ext in excluded_extensions or any(name_to_check.lower().endswith(ex) for ex in excluded_extensions):
                    continue

            torrent_link = self._extract_torrent_link(stream)
            if torrent_link is not None:
                candidates.append(
                    {
                        "link": torrent_link,
                        "title": self._extract_title(stream),
                        "poster": self._extract_poster(stream),
                        "index": self._extract_index(stream),
                        "filename": self._extract_filename(stream),
                        "video_size": self._extract_video_size(stream),
                    }
                )
            else:
                raw_url = stream.get("url")
                if isinstance(raw_url, str) and raw_url.startswith(("http://", "https://")):
                    candidates.append(
                        {
                            "link": raw_url,
                            "title": self._extract_title(stream),
                            "poster": self._extract_poster(stream),
                            "index": self._extract_index(stream) or 0,
                            "filename": self._extract_filename(stream),
                            "video_size": self._extract_video_size(stream),
                        }
                    )
        return candidates

    def _has_playable_target(self, stream: dict) -> bool:
        if self._extract_torrent_link(stream):
            return True
        # externalUrl alone is a link to open in a browser, not a playable
        # stream: upstream addons use it for donation/ads placeholder cards.
        for key in ("url", "ytId"):
            value = stream.get(key)
            if isinstance(value, str) and value.strip():
                return True
        return False

    def _extract_torrent_link(self, stream: dict) -> str | None:
        candidates = [
            stream.get("magnetUrl"),
            stream.get("magnet"),
            stream.get("infoHash"),
            stream.get("externalUrl"),
            stream.get("url"),
        ]
        behavior_hints = stream.get("behaviorHints")
        if isinstance(behavior_hints, dict):
            candidates.append(behavior_hints.get("magnet"))
            proxy_headers = behavior_hints.get("proxyHeaders")
            if isinstance(proxy_headers, dict):
                request_headers = proxy_headers.get("request")
                if isinstance(request_headers, dict):
                    candidates.append(request_headers.get("x-infohash"))

        for candidate in candidates:
            if isinstance(candidate, str):
                candidate = candidate.strip()
                if candidate.startswith("magnet:"):
                    return candidate
                if self._is_torrent_url(candidate):
                    return candidate
            infohash = extract_infohash(candidate)
            if infohash:
                return infohash
        return None

    def _is_torrent_url(self, value: str) -> bool:
        if not value.startswith(("http://", "https://")):
            return False
        return urlparse(value).path.endswith(".torrent")

    def _extract_title(self, stream: dict) -> str | None:
        parts = []
        for key in ("title", "name", "description"):
            value = stream.get(key)
            if isinstance(value, str) and value.strip():
                clean_value = value.strip().replace("\r\n", " ").replace("\n", " ")
                if clean_value:
                    parts.append(clean_value)
        if not parts:
            return None
        joined = " - ".join(parts)
        if len(joined) > 255:
            return joined[:252] + "..."
        return joined

    def _extract_poster(self, stream: dict) -> str | None:
        for key in ("poster", "thumbnail"):
            value = stream.get(key)
            if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
                return value.strip()
        behavior_hints = stream.get("behaviorHints")
        if isinstance(behavior_hints, dict):
            value = behavior_hints.get("poster")
            if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
                return value.strip()
        return None

    def _extract_index(self, stream: dict) -> int | None:
        value = stream.get("fileIdx")
        if value is None:
            value = stream.get("fileIndex")
        if not isinstance(value, int):
            return None
        return value + 1

    def _extract_filename(self, stream: dict) -> str | None:
        behavior_hints = stream.get("behaviorHints")
        if isinstance(behavior_hints, dict):
            value = behavior_hints.get("filename")
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _extract_video_size(self, stream: dict) -> int | None:
        behavior_hints = stream.get("behaviorHints")
        if not isinstance(behavior_hints, dict):
            return None
        value = behavior_hints.get("videoSize")
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return None

    def _build_playback_url(
        self,
        link: str,
        title: str | None,
        poster: str | None,
        category: str | None,
        index: int | None,
        content_type: str | None,
        content_id: str | None,
        is_cached: bool = False,
        filename: str | None = None,
        video_size: int | None = None,
    ) -> str:
        params = {"link": link}
        if title:
            params["title"] = title
        if poster:
            params["poster"] = poster
        if category:
            params["category"] = category
        if index is not None:
            params["index"] = str(index)
        if content_type:
            params["content_type"] = content_type
        if content_id:
            params["content_id"] = content_id
        if filename:
            params["filename"] = filename
        if video_size:
            params["video_size"] = str(video_size)
        return f"{self.public_base_url}/play?{urlencode(params)}"

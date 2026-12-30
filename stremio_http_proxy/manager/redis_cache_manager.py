import json
from typing import Any

from injector import inject
import redis.asyncio as aioredis

from stremio_http_proxy.logger.logger_factory import LoggerFactory

LUA_RELEASE_LOCK = (
    'if redis.call("get", KEYS[1]) == ARGV[1] then '
    'return redis.call("del", KEYS[1]) '
    'else return 0 end'
)


class RedisCacheManager:
    @inject
    def __init__(
        self,
        redis_url: str,
        logger_factory: LoggerFactory,
        enabled: bool = True,
        default_ttl_seconds: int = 172800,
        redis_client: aioredis.Redis | None = None,
    ):
        self.redis_url = redis_url
        self.enabled = enabled
        self.default_ttl_seconds = default_ttl_seconds
        self.logger = logger_factory.get_logger("stremio_http_proxy.redis_cache", "redis_cache.log")
        self._client = redis_client

    def _get_client(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
            )
        return self._client

    async def get(self, key: str) -> Any | None:
        if not self.enabled:
            return None
        try:
            client = self._get_client()
            raw = await client.get(key)
            if raw is None:
                return None
            return json.loads(raw)
        except Exception as e:
            self.logger.warning("Redis get error for key %s: %s", key, e)
            return None

    async def set(self, key: str, value: Any, ttl_seconds: int | None = None) -> bool:
        if not self.enabled:
            return False
        try:
            client = self._get_client()
            serialized = json.dumps(value)
            ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
            if ttl > 0:
                await client.set(key, serialized, ex=ttl)
            else:
                await client.set(key, serialized)
            return True
        except Exception as e:
            self.logger.warning("Redis set error for key %s: %s", key, e)
            return False

    async def set_if_absent(self, key: str, value: Any, ttl_seconds: int) -> bool:
        # Returns True when the caller acquired the key. Redis is the prefetch
        # lock backend, so when caching is disabled or unavailable we fail open
        # and let the caller proceed without mutual exclusion.
        if not self.enabled:
            return True
        try:
            client = self._get_client()
            serialized = json.dumps(value)
            return bool(await client.set(key, serialized, ex=ttl_seconds, nx=True))
        except Exception as e:
            self.logger.warning("Redis set_if_absent error for key %s: %s", key, e)
            return True

    async def delete(self, key: str) -> bool:
        if not self.enabled:
            return False
        try:
            client = self._get_client()
            await client.delete(key)
            return True
        except Exception as e:
            self.logger.warning("Redis delete error for key %s: %s", key, e)
            return False

    async def exists(self, key: str) -> bool:
        if not self.enabled:
            return False
        try:
            client = self._get_client()
            res = await client.exists(key)
            return bool(res)
        except Exception as e:
            self.logger.warning("Redis exists error for key %s: %s", key, e)
            return False

    def _new_client(self) -> aioredis.Redis:
        # Fresh client per lock operation: lock helpers are called inside
        # asyncio.run() loops of Celery tasks, and a client bound to a
        # closed loop raises "Event loop is closed".
        return aioredis.from_url(
            self.redis_url,
            decode_responses=True,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )

    async def acquire_lock(self, key: str, token: str, ttl_seconds: int) -> bool:
        # Fail open when Redis is disabled or unavailable, like set_if_absent.
        if not self.enabled:
            return True
        client = self._new_client()
        try:
            return bool(await client.set(key, token, ex=ttl_seconds, nx=True))
        except Exception as e:
            self.logger.warning("Redis acquire_lock error for key %s: %s", key, e)
            return True
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    async def release_lock(self, key: str, token: str) -> bool:
        if not self.enabled:
            return False
        client = self._new_client()
        try:
            result = await client.eval(LUA_RELEASE_LOCK, 1, key, token)
            return bool(result)
        except Exception as e:
            self.logger.warning("Redis release_lock error for key %s: %s", key, e)
            return False
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    async def is_locked(self, key: str) -> bool:
        if not self.enabled:
            return False
        client = self._new_client()
        try:
            return bool(await client.exists(key))
        except Exception as e:
            self.logger.warning("Redis is_locked error for key %s: %s", key, e)
            return False
        finally:
            try:
                await client.aclose()
            except Exception:
                pass

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None

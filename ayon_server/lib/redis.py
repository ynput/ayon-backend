import inspect
import json
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel
from redis import asyncio as aioredis
from redis.asyncio.client import PubSub
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialWithJitterBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from ayon_server.config import ayonconfig
from ayon_server.logging import logger
from ayon_server.utils import json_dumps, json_loads

GET_SIZE_SCRIPT = """
local cursor = "0"
local total_size = 0
local key_pattern = ARGV[1]

repeat
    local result = redis.call("SCAN", cursor, "MATCH", key_pattern, "COUNT", 1000)
    cursor = result[1]
    local keys = result[2]

    for i, key in ipairs(keys) do
        total_size = total_size + redis.call("MEMORY", "USAGE", key)
    end
until cursor == "0"

return total_size
"""

# Delete the lock only if it is still held by the caller. It may have expired
# and been acquired by another instance in the meantime.
RELEASE_LOCK_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

# Extend the lock only if it is still held by the caller
EXTEND_LOCK_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], ARGV[2])
end
return 0
"""

T = TypeVar("T", bound=Callable[..., Coroutine[Any, Any, Any]])


def _make_cache_key(
    func: Callable[..., Any],
    ns: str,
    key_template: str,
    *args: Any,  # noqa: ANN401
    **kwargs: Any,  # noqa: ANN401
) -> str:
    """
    Generates the full Redis key from the namespace, key template,
    and function arguments.
    """
    try:
        sig = inspect.signature(func)
        bound_args = sig.bind(*args, **kwargs)
        bound_args.apply_defaults()

        format_args = {
            k: v
            for i, (k, v) in enumerate(bound_args.arguments.items())
            if i > 0 or k != "self"  # Exclude the 'self' argument from key generation
        }

        key = key_template.format(**format_args)

    except Exception as e:
        logger.warning(
            f"Could not format cache key for {func.__name__}. "
            f"Falling back to default key generation. Error: {e}"
        )

        sig = inspect.signature(func)
        params = list(sig.parameters.values())

        skip_first = False
        if args and params:
            first_param = params[0]
            if (
                first_param is not None
                and first_param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD
            ):
                skip_first = True

        relevant_args = args[1:] if skip_first else args
        arg_str = "_".join(str(a) for a in relevant_args)

        kwarg_str = "_".join(f"{k}_{v}" for k, v in kwargs.items())
        key = f"{func.__name__}_{arg_str}_{kwarg_str}"

    return f"{ns}:{key}"


# Lua scripts run atomically: no other command can run between the check and SREM
SREM_IF_MISSING = """
if redis.call('EXISTS', KEYS[2]) == 0 then
    return redis.call('SREM', KEYS[1], ARGV[1])
end
return 0
"""


class Redis:
    connected: bool = False
    redis_pool: aioredis.Redis
    prefix: str = ""

    @classmethod
    async def connect(cls) -> None:
        """Create a Redis connection pool"""
        # A blocking pool makes requests wait for a free connection.
        # The default pool raises "Too many connections" instead, which
        # fails requests (HTTP 500) during bursts of concurrent requests.
        #
        # A client created with `from_pool` doesn't apply its default retry
        # policy, so connections from this pool must get one here. Without it
        # they never retry (Retry(NoBackoff(), 0)).
        #
        # After a Redis/Dragonfly master failover the pool still holds
        # connections to the old master. Each of them failed its next command
        # with "Connection lost" (HTTP 500), for as long as it took to use
        # every pooled connection once. With retries, a failed command is
        # sent again over a new connection, which resolves the service to
        # the new master. The health check pings a connection that has been
        # idle for a while before using it, so a dead connection whose
        # peer doesn't answer at all is found by the ping, not the command.
        #
        pool = aioredis.BlockingConnectionPool.from_url(
            ayonconfig.redis_url,
            max_connections=ayonconfig.redis_pool_size,
            timeout=ayonconfig.redis_pool_timeout,
            retry=Retry(
                ExponentialWithJitterBackoff(cap=1.0, base=0.05),
                ayonconfig.redis_retries,
            ),
            retry_on_error=[RedisConnectionError, RedisTimeoutError],
            health_check_interval=ayonconfig.redis_health_check_interval,
        )
        cls.redis_pool = aioredis.Redis.from_pool(pool)

        try:
            t = cls.redis_pool.ping()
            if isinstance(t, Awaitable):
                res = await t
            else:
                res = t
            if not res:
                raise ConnectionError("Failed to connect to Redis")
        except Exception as e:
            raise ConnectionError("Failed to connect to Redis") from e

        cls.connected = True
        cls.prefix = (
            f"{ayonconfig.redis_key_prefix}-" if ayonconfig.redis_key_prefix else ""
        )

    @classmethod
    async def get(cls, namespace: str, key: str) -> Any:
        """Get a value from Redis"""
        if not cls.connected:
            await cls.connect()
        value = await cls.redis_pool.get(f"{cls.prefix}{namespace}-{key}")
        return value

    @classmethod
    async def getdel(cls, namespace: str, key: str) -> Any:
        """Get a value from Redis and delete it atomically."""
        if not cls.connected:
            await cls.connect()
        return await cls.redis_pool.getdel(f"{cls.prefix}{namespace}-{key}")

    @classmethod
    async def get_json(cls, namespace: str, key: str) -> Any:
        """Get a JSON-serialized value from Redis"""
        if not cls.connected:
            await cls.connect()
        value = await cls.get(namespace, key)
        if value is None:
            return None
        try:
            return json_loads(value)
        except Exception as e:
            raise ValueError(f"Invalid JSON in {namespace}-{key}") from e

    @classmethod
    async def set(
        cls, namespace: str, key: str, value: str | bytes, ttl: int = 0
    ) -> None:
        """Create/update a record in Redis

        Optional ttl argument may be provided to set expiration time.
        """
        if not cls.connected:
            await cls.connect()
        command = ["set", f"{cls.prefix}{namespace}-{key}", value]
        if ttl:
            command.extend(["ex", str(ttl)])

        await cls.redis_pool.execute_command(*command)

    @classmethod
    async def set_json(cls, namespace: str, key: str, value: Any, ttl: int = 0) -> None:
        """Create/update a record in Redis with JSON-serialized value"""
        payload = json_dumps(value)
        await cls.set(namespace, key, payload, ttl)

    @classmethod
    async def delete(cls, namespace: str, key: str) -> None:
        """Delete a record from Redis"""
        if not cls.connected:
            await cls.connect()
        await cls.redis_pool.delete(f"{cls.prefix}{namespace}-{key}")

    @classmethod
    async def acquire_lock(cls, namespace: str, key: str, ttl: int) -> str | None:
        """Acquire a lock shared by all server instances

        Returns a token needed to release the lock, or None if the lock
        is held by someone else. The lock expires after `ttl` seconds,
        so a crashed holder cannot keep it forever.
        """
        if not cls.connected:
            await cls.connect()
        token = uuid.uuid4().hex
        acquired = await cls.redis_pool.set(
            f"{cls.prefix}{namespace}-{key}", token, nx=True, ex=ttl
        )
        return token if acquired else None

    @classmethod
    async def release_lock(cls, namespace: str, key: str, token: str) -> None:
        """Release a lock acquired with `acquire_lock`"""
        if not cls.connected:
            await cls.connect()
        await cls.redis_pool.eval(
            RELEASE_LOCK_SCRIPT, 1, f"{cls.prefix}{namespace}-{key}", token
        )

    @classmethod
    async def extend_lock(cls, namespace: str, key: str, token: str, ttl: int) -> bool:
        """Extend a lock acquired with `acquire_lock` to expire in `ttl` seconds

        Returns False if the lock is not held by the caller anymore.
        """
        if not cls.connected:
            await cls.connect()
        extended = await cls.redis_pool.eval(
            EXTEND_LOCK_SCRIPT, 1, f"{cls.prefix}{namespace}-{key}", token, ttl
        )
        return bool(extended)

    @classmethod
    async def incr(cls, namespace: str, key: str, *, ttl: int = 0) -> int:
        """Increment a value in Redis"""
        if not cls.connected:
            await cls.connect()
        res = await cls.redis_pool.incr(f"{cls.prefix}{namespace}-{key}")
        if ttl:
            await cls.redis_pool.expire(f"{cls.prefix}{namespace}-{key}", ttl)
        return res

    @classmethod
    async def decr(cls, namespace: str, key: str, *, ttl: int = 0) -> int:
        """Decrement a value in Redis"""
        if not cls.connected:
            await cls.connect()
        res = await cls.redis_pool.decr(f"{cls.prefix}{namespace}-{key}")
        if ttl:
            await cls.redis_pool.expire(f"{cls.prefix}{namespace}-{key}", ttl)
        return res

    @classmethod
    async def expire(cls, namespace: str, key: str, ttl: int) -> None:
        """Set a TTL for a key in Redis"""
        if not cls.connected:
            await cls.connect()
        await cls.redis_pool.expire(f"{cls.prefix}{namespace}-{key}", ttl)

    @classmethod
    async def sadd(cls, namespace: str, key: str, *members: str) -> None:
        """Add members to a set in Redis"""
        if not cls.connected:
            await cls.connect()
        await cls.redis_pool.sadd(f"{cls.prefix}{namespace}-{key}", *members)

    @classmethod
    async def srem(cls, namespace: str, key: str, *members: str) -> None:
        """Remove members from a set in Redis"""
        if not cls.connected:
            await cls.connect()
        await cls.redis_pool.srem(f"{cls.prefix}{namespace}-{key}", *members)

    @classmethod
    async def smembers(cls, namespace: str, key: str) -> list[str]:
        """Get all members of a set in Redis"""
        if not cls.connected:
            await cls.connect()
        members = await cls.redis_pool.smembers(f"{cls.prefix}{namespace}-{key}")
        return [m.decode() if isinstance(m, bytes) else str(m) for m in members]

    @classmethod
    async def srem_if_missing(cls, namespace: str, key: str, member: str) -> None:
        """Remove `member` from the set `key`, unless the key `member` exists.

        Both keys are in the same namespace. The check and the removal
        are atomic, so a concurrent writer recreating the `member` key
        can't have its member removed.
        """
        if not cls.connected:
            await cls.connect()
        await cls.redis_pool.eval(
            SREM_IF_MISSING,
            2,
            f"{cls.prefix}{namespace}-{key}",
            f"{cls.prefix}{namespace}-{member}",
            member,
        )

    @classmethod
    async def pubsub(cls) -> PubSub:
        """Create a Redis pubsub connection"""
        if not cls.connected:
            await cls.connect()
        return cls.redis_pool.pubsub()

    @classmethod
    async def publish(cls, message: str, channel: str | None = None) -> None:
        """Publish a message to a Redis channel"""
        if not cls.connected:
            await cls.connect()
        if channel is None:
            channel = ayonconfig.redis_channel
        await cls.redis_pool.publish(channel, message)

    @classmethod
    async def keys(cls, namespace: str) -> list[str]:
        if not cls.connected:
            await cls.connect()
        # SCAN instead of KEYS: KEYS blocks Redis while walking the whole keyspace.
        # SCAN may return a key more than once, hence the set.
        keys = {
            key
            async for key in cls.redis_pool.scan_iter(
                match=f"{cls.prefix}{namespace}-*", count=1000
            )
        }
        result = []
        for key in keys:
            if isinstance(key, bytes):
                key_str = key.decode("ascii")
            else:
                key_str = str(key)
            result.append(key_str.removeprefix(f"{cls.prefix}{namespace}-"))
        return result

    @classmethod
    async def delete_ns(cls, namespace: str):
        """Delete all keys of the namespace and bump its generation.

        Readers put `generation-<namespace>` in their cache keys, so a build
        which started before the deletion stores its (stale) result under
        a key nobody reads anymore. Bumped first, the key is outside the namespace.
        """
        await cls.incr("generation", namespace)
        for key in await cls.keys(namespace):
            await cls.delete(namespace, key)

    @classmethod
    async def iterate(cls, namespace: str):
        """Iterate over stored keys and yield [key, payload] tuples
        matching given namespace.
        """
        if not cls.connected:
            await cls.connect()

        seen: set[bytes] = set()
        async for key in cls.redis_pool.scan_iter(
            match=f"{cls.prefix}{namespace}-*", count=1000
        ):
            # SCAN may return a key more than once
            if key in seen:
                continue
            seen.add(key)
            key_without_ns = key.decode("ascii").removeprefix(
                f"{cls.prefix}{namespace}-"
            )
            payload = await cls.redis_pool.get(key)
            yield key_without_ns, payload

    @classmethod
    async def get_total_size(cls) -> int:
        """Get total memory usage of all keys in with the current prefix"""

        if not cls.connected:
            await cls.connect()

        try:
            result: Awaitable[str] | str = cls.redis_pool.eval(
                GET_SIZE_SCRIPT, 0, f"{cls.prefix}*"
            )

            if isinstance(result, Awaitable):
                value = await result
            else:
                value = result
        except Exception:
            return 0

        if value is None:
            return 0
        return int(value)

    @classmethod
    def cached(
        cls,
        ns: str,
        key: str,
        ttl: int = 60 * 5,
        model: type[BaseModel] | Literal["bytes"] | None = None,
        auto_extend: bool = False,
    ) -> Callable[[T], T]:
        """
        Decorator to cache the result of an async function in Redis.
        The function must return a JSON-serializable object.
        """

        def decorator(func: T) -> T:
            @wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                full_key = _make_cache_key(func, ns, key, *args, **kwargs)

                result: T

                if model == "bytes":
                    cached_result = await cls.get(ns, full_key.removeprefix(f"{ns}:"))
                else:
                    cached_result = await cls.get_json(
                        ns, full_key.removeprefix(f"{ns}:")
                    )

                if cached_result is not None:
                    # Too noisy
                    # logger.trace(f"Cache hit for key: {full_key}")
                    if model and model != "bytes":
                        try:
                            result = cast(T, model(**cached_result))
                        except (TypeError, json.JSONDecodeError) as e:
                            logger.error(
                                f"Failed to parse cached result for {full_key}: {e}"
                            )
                            # Fall through to recompute the value
                    else:
                        result = cached_result

                    if result:
                        if auto_extend:
                            await cls.expire(ns, full_key.removeprefix(f"{ns}:"), ttl)
                        return result

                logger.trace(f"Cache miss for key: {full_key}")
                result = await func(*args, **kwargs)

                if result is not None:
                    try:
                        if model == "bytes":
                            await cls.set(
                                ns,
                                full_key.removeprefix(f"{ns}:"),
                                cast(bytes, result),
                                ttl=ttl,
                            )
                        else:
                            val = (
                                result.model_dump()
                                if isinstance(result, BaseModel)
                                else result
                            )

                            await cls.set_json(
                                ns,
                                full_key.removeprefix(f"{ns}:"),
                                val,
                                ttl=ttl,
                            )
                    except (TypeError, json.JSONDecodeError, ConnectionError) as e:
                        logger.warning(f"Failed to set cache for {full_key}: {e}")

                return result

            return wrapper  # type: ignore[return-value]

        return decorator

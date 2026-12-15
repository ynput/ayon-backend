"""One-time token validation against a real Redis (AYON_REDIS_URL)."""

import asyncio

from ayon_server.helpers.crypto import EncryptedData
from ayon_server.lib.redis import Redis


def test_nonce_is_consumed_once_concurrently(run, redis, monkeypatch) -> None:
    async def scenario() -> None:
        encrypted = EncryptedData(token="one-time-token", data={}, timestamp=123)
        await encrypted.set_nonce()

        # Force both legacy GET calls to finish before either caller can DELETE.
        # GETDEL does not use this path: Redis serializes the atomic commands.
        original_get = Redis.get
        barrier = asyncio.Barrier(2)

        async def concurrent_get(namespace: str, key: str):
            value = await original_get(namespace, key)
            await barrier.wait()
            return value

        monkeypatch.setattr(Redis, "get", concurrent_get)

        results = await asyncio.gather(
            encrypted.validate_nonce(), encrypted.validate_nonce()
        )

        assert sorted(results) == [False, True]
        assert await encrypted.validate_nonce() is False

    run(scenario())

"""Redis helpers and replica tracking against a real Redis (AYON_REDIS_URL).

Skipped when Redis is not available. See the `redis` fixture in conftest.py.
"""

import asyncio
from urllib.parse import urlparse

from ayon_server.config import ayonconfig
from ayon_server.helpers.replicas import (
    REPLICA_INDEX,
    REPLICA_NS,
    ReplicaInfo,
    ServerReplicas,
)
from ayon_server.lib.redis import Redis


def test_keys_lists_each_key_once(run, redis) -> None:
    async def scenario() -> None:
        # More keys than one SCAN batch (count=1000), plus keys outside the namespace
        expected = {f"k{i}" for i in range(2500)}
        for key in expected:
            await Redis.set("scan", key, "1")
        await Redis.set("other", "k0", "1")

        keys = await Redis.keys("scan")
        assert len(keys) == len(expected)
        assert set(keys) == expected

        iterated = [key async for key, _ in Redis.iterate("scan")]
        assert sorted(iterated) == sorted(expected)

        assert await Redis.keys("missing") == []

    run(scenario())


def test_set_helpers(run, redis) -> None:
    async def scenario() -> None:
        assert await Redis.smembers("sets", "s") == []

        await Redis.sadd("sets", "s", "a", "b")
        await Redis.sadd("sets", "s", "a")
        assert sorted(await Redis.smembers("sets", "s")) == ["a", "b"]

        await Redis.srem("sets", "s", "a", "missing")
        assert await Redis.smembers("sets", "s") == ["b"]

    run(scenario())


def test_srem_if_missing(run, redis) -> None:
    async def scenario() -> None:
        await Redis.sadd("ns", "index", "alive", "dead")
        await Redis.set("ns", "alive", "1")

        await Redis.srem_if_missing("ns", "index", "alive")
        await Redis.srem_if_missing("ns", "index", "dead")
        await Redis.srem_if_missing("ns", "index", "not-a-member")

        assert await Redis.smembers("ns", "index") == ["alive"]

    run(scenario())


def make_replica(replica_id: str, **kwargs) -> ReplicaInfo:
    data = {
        "id": replica_id,
        "hostname": f"host-{replica_id}",
        "version": "1.0.0+202611271200",
        "boot_time": 0.0,
        "ready": True,
        "addons": {"core": ["1.0.0"]},
    }
    return ReplicaInfo(**(data | kwargs))


async def alive() -> list[ReplicaInfo]:
    return [r async for r in ServerReplicas.iter()]


def test_replicas(run, redis) -> None:
    async def scenario() -> None:
        assert await alive() == []
        assert ServerReplicas.out_of_sync([]) == 0

        a = make_replica("a")
        await ServerReplicas.save(a, ttl=30)
        await ServerReplicas.save(a, ttl=30)  # repeated heartbeat
        await ServerReplicas.save(make_replica("b"), ttl=30)
        await ServerReplicas.save(make_replica("c", version="2.0.0"), ttl=30)
        # starting replicas have no addons yet and don't count as out of sync
        await ServerReplicas.save(make_replica("d", ready=False, addons={}), ttl=30)

        replicas = {r.id: r for r in await alive()}
        assert sorted(replicas) == ["a", "b", "c", "d"]
        assert replicas["a"] == a
        assert ServerReplicas.out_of_sync(list(replicas.values())) == 1

        # Clean shutdown
        await ServerReplicas.delete("c")
        replicas = await alive()
        assert len(replicas) == 3
        assert ServerReplicas.out_of_sync(replicas) == 0

        # Died without a clean shutdown: the key expires, the reader prunes the id
        await Redis.delete(REPLICA_NS, "b")
        assert len(await alive()) == 2
        assert sorted(await Redis.smembers(REPLICA_NS, REPLICA_INDEX)) == ["a", "d"]

        # A late heartbeat brings it back
        await ServerReplicas.save(make_replica("b"), ttl=30)
        assert len(await alive()) == 3

    run(scenario())


def test_replicas_skip_invalid_payload(run, redis) -> None:
    async def scenario() -> None:
        await ServerReplicas.save(make_replica("a"), ttl=30)
        # e.g. written by a replica running a different version
        await Redis.set_json(REPLICA_NS, "old", {"id": "old"}, ttl=30)
        await Redis.sadd(REPLICA_NS, REPLICA_INDEX, "old")

        assert [r.id async for r in ServerReplicas.iter()] == ["a"]

    run(scenario())


def test_commands_survive_a_silent_old_master(run, redis, monkeypatch) -> None:
    """After a failover the pooled connections lead to a master that doesn't answer.

    A proxy in front of Redis stops answering on the connections it already
    has (no FIN, like a host that is gone), while new connections still work.
    """

    async def scenario() -> None:
        upstream = urlparse(ayonconfig.redis_url)
        dead: set[asyncio.StreamWriter] = set()
        alive: set[asyncio.StreamWriter] = set()

        async def pump(reader, writer, client) -> None:
            while data := await reader.read(65536):
                if client not in dead:
                    writer.write(data)

        async def handle(reader, writer) -> None:
            up_reader, up_writer = await asyncio.open_connection(
                upstream.hostname, upstream.port or 6379
            )
            alive.add(writer)
            await asyncio.gather(
                pump(reader, up_writer, writer),
                pump(up_reader, writer, writer),
                return_exceptions=True,
            )

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        original_pool = Redis.redis_pool
        monkeypatch.setattr(
            ayonconfig,
            "redis_url",
            f"redis://127.0.0.1:{port}{upstream.path}?socket_timeout=0.5",
        )
        try:
            await Redis.connect()
            await Redis.set("failover", "k", "1")
            dead.update(alive)
            assert await Redis.get("failover", "k") == b"1"
        finally:
            await Redis.redis_pool.connection_pool.disconnect()
            Redis.redis_pool = original_pool
            server.close()

    run(scenario())

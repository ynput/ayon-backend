"""Ynput Cloud access tokens: legacy key upgrade, refresh, replicas, revocation."""

import asyncio
from typing import Any

import httpx
import pytest

from ayon_server.exceptions import ForbiddenException
from ayon_server.helpers.cloud import ACCESS_TOKEN_KEY, CloudUtils
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis

INSTANCE_ID = "8c0a8bb4-5c56-4a58-9b4d-6a4f2b8b1f00"
LEGACY_KEY = "a" * 64


class Cloud:
    """Fake Redis, secrets table and Ynput Cloud token endpoint."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, secret: str | None) -> None:
        self.redis: dict[tuple[str, str], Any] = {}
        self.secret = secret
        self.requests: list[tuple[dict[str, str], dict[str, str]]] = []
        self.responses: list[httpx.Response] = []

        async def r_get(ns: str, key: str) -> Any:
            return self.redis.get((ns, key))

        async def r_set(ns: str, key: str, value: Any, ttl: int = 0) -> None:
            self.redis[(ns, key)] = value

        async def r_delete(ns: str, key: str) -> None:
            self.redis.pop((ns, key), None)

        async def acquire_lock(ns: str, key: str, ttl: int) -> str | None:
            if (ns, key) in self.redis:
                return None
            self.redis[(ns, key)] = "lock"
            return "lock"

        async def release_lock(ns: str, key: str, token: str) -> None:
            self.redis.pop((ns, key), None)

        async def fetchrow(query: str, *args: Any) -> Any:
            assert "public.secrets" in query
            return {"value": self.secret} if self.secret else None

        async def execute(query: str, *args: Any) -> None:
            if query.strip().startswith("INSERT INTO public.secrets"):
                self.secret = args[0]
            elif query.strip().startswith("DELETE FROM public.secrets"):
                self.secret = None

        async def request_token(
            payload: dict[str, str], headers: dict[str, str] | None = None
        ) -> httpx.Response:
            self.requests.append((payload, headers or {}))
            await asyncio.sleep(0.01)  # let other replicas run meanwhile
            return self.responses.pop(0)

        for name, fn in [
            ("get", r_get),
            ("set", r_set),
            ("delete", r_delete),
            ("acquire_lock", acquire_lock),
            ("release_lock", release_lock),
        ]:
            monkeypatch.setattr(Redis, name, fn)
        monkeypatch.setattr(Postgres, "fetchrow", fetchrow)
        monkeypatch.setattr(Postgres, "execute", execute)
        monkeypatch.setattr(CloudUtils, "_request_token", request_token)
        monkeypatch.setattr(CloudUtils, "instance_id", INSTANCE_ID)

    def token_response(self, refresh_token: str | None) -> None:
        self.responses.append(
            httpx.Response(
                200,
                json={
                    "accessToken": f"access-{len(self.responses)}",
                    "expiresIn": 3600,
                    "refreshToken": refresh_token,
                },
            )
        )


@pytest.mark.anyio
async def test_legacy_key_is_upgraded(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = Cloud(monkeypatch, LEGACY_KEY)
    cloud.token_response("ycrt_new")

    headers = await CloudUtils.get_api_headers()

    assert headers["Authorization"] == "Bearer access-0"
    assert "x-ynput-cloud-key" not in headers
    assert cloud.secret == "ycrt_new"
    payload, sent = cloud.requests[0]
    assert payload == {}
    assert sent["x-ynput-cloud-key"] == LEGACY_KEY


@pytest.mark.anyio
async def test_legacy_key_kept_without_cloud_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud(monkeypatch, LEGACY_KEY)
    cloud.responses.append(httpx.Response(404))

    for _ in range(3):
        headers = await CloudUtils.get_api_headers()
        assert headers["x-ynput-cloud-key"] == LEGACY_KEY
        assert "Authorization" not in headers
    assert len(cloud.requests) == 1  # backs off after a failed upgrade
    assert cloud.secret == LEGACY_KEY


@pytest.mark.anyio
async def test_replicas_refresh_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = Cloud(monkeypatch, "ycrt_old")
    cloud.token_response("ycrt_new")

    tokens = await asyncio.gather(*(CloudUtils.get_access_token() for _ in range(10)))

    assert set(tokens) == {"access-0"}
    assert len(cloud.requests) == 1
    assert cloud.requests[0][0] == {
        "instanceId": INSTANCE_ID,
        "refreshToken": "ycrt_old",
    }
    assert cloud.secret == "ycrt_new"


@pytest.mark.anyio
async def test_lost_rotation_race_keeps_stored_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud(monkeypatch, "ycrt_current")
    cloud.token_response(None)

    assert await CloudUtils.get_access_token() == "access-0"
    assert cloud.secret == "ycrt_current"


@pytest.mark.anyio
async def test_refused_refresh_token_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud(monkeypatch, "ycrt_cloned")
    cloud.responses.append(httpx.Response(401))

    with pytest.raises(ForbiddenException):
        await CloudUtils.get_api_headers()
    assert cloud.secret is None


@pytest.mark.anyio
async def test_connect_with_code(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = Cloud(monkeypatch, None)
    cloud.token_response("ycrt_first")

    await CloudUtils.connect_with_code("one-time")

    assert cloud.requests[0][0] == {"instanceId": INSTANCE_ID, "code": "one-time"}
    assert cloud.secret == "ycrt_first"
    assert await CloudUtils.get_access_token() == "access-0"
    assert len(cloud.requests) == 1  # cached


@pytest.mark.anyio
@pytest.mark.parametrize("refresh_status", [200, 401])
async def test_connect_during_refresh_keeps_new_credentials(
    monkeypatch: pytest.MonkeyPatch, refresh_status: int
) -> None:
    cloud = Cloud(monkeypatch, "ycrt_old")
    tokens = {"accessToken": "old", "expiresIn": 3600, "refreshToken": "ycrt_rotated"}
    new_tokens = {"accessToken": "new", "expiresIn": 3600, "refreshToken": "ycrt_new"}

    async def request_token(
        payload: dict[str, str], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        if "code" in payload:
            return httpx.Response(200, json=new_tokens)
        await asyncio.sleep(0.05)  # the refresh finishes after the code exchange
        return httpx.Response(refresh_status, json=tokens)

    monkeypatch.setattr(CloudUtils, "_request_token", request_token)

    refresh = asyncio.create_task(CloudUtils.get_access_token())
    await asyncio.sleep(0.01)
    await CloudUtils.connect_with_code("one-time")
    await asyncio.gather(refresh, return_exceptions=True)

    assert cloud.secret == "ycrt_new"
    assert await CloudUtils.get_access_token() == "new"


@pytest.mark.anyio
async def test_cloud_info_retries_with_new_access_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud(monkeypatch, "ycrt_old")
    cloud.redis[("global", ACCESS_TOKEN_KEY)] = "expired"
    cloud.token_response("ycrt_new")
    sent: list[str] = []

    async def set_json(ns: str, key: str, value: Any, ttl: int = 0) -> None:
        cloud.redis[(ns, key)] = value

    async def get(self: Any, url: str, headers: dict[str, str]) -> httpx.Response:
        sent.append(headers["Authorization"])
        if len(sent) == 1:
            return httpx.Response(401)
        return httpx.Response(200, json={"instance_id": INSTANCE_ID})

    monkeypatch.setattr(Redis, "set_json", set_json)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)

    info = await CloudUtils.request_cloud_info(INSTANCE_ID)

    assert info.connected
    assert sent == ["Bearer expired", "Bearer access-0"]
    assert cloud.redis[("global", "cloudinfo")]["connected"]

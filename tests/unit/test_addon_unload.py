"""Unloading deleted addon versions without a restart (hot-unload)."""

import asyncio
import functools
import gc
import shutil
import sys
import weakref
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ayon_server import installer
from ayon_server.addons.library import AddonLibrary
from ayon_server.api import lifespan
from ayon_server.background import replica_heartbeat
from ayon_server.events import EventStream
from ayon_server.helpers.replicas import ReplicaInfo, ServerReplicas
from ayon_server.installer.addons import AddonZipInfo

pytestmark = pytest.mark.anyio

SERVER = """
import asyncio

from fastapi import APIRouter
from pydantic import BaseModel

from ayon_server.addons import BaseServerAddon
from ayon_server.events import EventStream

router = APIRouter()
WORKERS = []  # background tasks of every instance, read by the tests


@router.get("/routed")
async def routed():
    return {{"routed": True}}


class Payload(BaseModel):
    name: str


@router.post("/routed")
async def post_routed(payload: Payload) -> Payload:
    return payload


async def module_handler(event):
    pass


class Addon(BaseServerAddon):
    def initialize(self):
        self.add_endpoint("hello", self.hello, method="GET")
        self.add_router(router)

    async def hello(self):
        return {{"version": self.version}}

    async def on_event(self, event):
        pass

    async def ws(self, websocket):
        await websocket.close()

    async def work(self):
        await asyncio.Event().wait()

    async def setup(self):
        EventStream.subscribe("entity.folder.created", self.on_event)
        EventStream.subscribe("entity.task.created", module_handler, all_nodes=True)
        self.worker = asyncio.create_task(self.work())
        WORKERS.append(self.worker)
{teardown}"""

TEARDOWN = """
    async def teardown(self):
        self.worker.cancel()
        try:
            await self.worker
        except asyncio.CancelledError:
            pass
"""


def make_addon(root: Path, name: str, version: str, teardown: bool = True) -> None:
    vdir = root / name / version
    (vdir / "server").mkdir(parents=True)
    (vdir / "package.py").write_text(f"name = {name!r}\nversion = {version!r}\n")
    code = SERVER.format(teardown=TEARDOWN if teardown else "")
    (vdir / "server" / "__init__.py").write_text(code)


@pytest.fixture
def addons_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(AddonLibrary, "get_addons_dir", lambda self: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "_instance", None)
    monkeypatch.setattr(EventStream, "local_hooks", {})
    monkeypatch.setattr(EventStream, "global_hooks", {})

    async def no_redis() -> None:
        AddonLibrary.clear_active_versions_cache()

    async def require_server_restart(_user, message: str) -> None:
        raise AssertionError(f"Unexpected restart: {message}")

    monkeypatch.setattr(AddonLibrary, "clear_addon_list_cache", no_redis)
    monkeypatch.setattr(lifespan, "require_server_restart", require_server_restart)
    make_addon(tmp_path, "foo", "1.0.0")
    make_addon(tmp_path, "foo", "1.1.0")
    make_addon(tmp_path, "bar", "2.0.0")
    yield tmp_path


@pytest.fixture
async def app(addons_dir: Path) -> FastAPI:
    app = FastAPI()
    for _, definition in AddonLibrary.items():
        for addon in definition.versions.values():
            assert await lifespan.run_addon_hook(addon, "setup") is None
    lifespan.init_addon_endpoints(app)
    return app


def route_paths(app: FastAPI, prefix: str) -> list[str]:
    return [
        path
        for route in app.router.routes
        if (path := lifespan._route_path(route)).startswith(prefix)
    ]


def hook_count() -> int:
    return sum(
        len(mapping)
        for hooks in (EventStream.local_hooks, EventStream.global_hooks)
        for mapping in hooks.values()
    )


unload = lifespan.unload_removed_addon_versions


async def test_nothing_deleted(addons_dir: Path, app: FastAPI) -> None:
    routes = len(app.router.routes)
    assert await unload(app) == []
    assert len(app.router.routes) == routes
    assert hook_count() == 6


async def test_unload_version(addons_dir: Path, app: FastAPI) -> None:
    shutil.rmtree(addons_dir / "foo" / "1.0.0")
    removed = await unload(app)

    assert [(a.name, a.version) for a in removed] == [("foo", "1.0.0")]
    assert list(AddonLibrary.getinstance()["foo"].versions) == ["1.1.0"]
    client = TestClient(app)
    assert client.get("/api/addons/foo/1.0.0/hello").status_code == 404
    assert client.get("/api/addons/foo/1.1.0/hello").json() == {"version": "1.1.0"}
    assert client.get("/api/addons/bar/2.0.0/hello").json() == {"version": "2.0.0"}
    # routers added with add_router are removed too
    assert client.get("/api/addons/foo/1.0.0/routed").status_code == 404
    assert client.get("/api/addons/foo/1.1.0/routed").json() == {"routed": True}
    assert not route_paths(app, "/api/addons/foo/1.0.0/")  # ws, openapi, docs
    # its teardown stopped its background task, the others keep running
    assert removed[0].worker.cancelled()
    assert not AddonLibrary.addon("foo", "1.1.0").worker.done()
    # both hooks of 1.0.0 are gone, those of 1.1.0 and bar stay
    assert hook_count() == 4

    assert await unload(app) == []  # idempotent


async def test_unload_whole_addon(addons_dir: Path, app: FastAPI) -> None:
    shutil.rmtree(addons_dir / "foo")
    removed = await unload(app)

    assert sorted(a.version for a in removed) == ["1.0.0", "1.1.0"]
    assert "foo" not in AddonLibrary.getinstance()
    assert "bar" in AddonLibrary.getinstance()
    client = TestClient(app)
    for version in ("1.0.0", "1.1.0"):
        assert client.get(f"/api/addons/foo/{version}/hello").status_code == 404
    assert hook_count() == 2


async def test_memory_freed(addons_dir: Path, app: FastAPI) -> None:
    """Nothing keeps the unloaded version, its class or its modules alive"""
    addon = AddonLibrary.addon("foo", "1.0.0")
    namespace = type(addon).__module__.split(".")[0]
    payload = sys.modules[
        type(addon).__module__
    ].Payload  # FastAPI wraps it in typing.Annotated
    refs = [weakref.ref(addon), weakref.ref(type(addon)), weakref.ref(payload)]
    del payload
    client = TestClient(app)
    client.get("/api/addons/foo/1.0.0/routed")  # build route caches
    client.post("/api/addons/foo/1.0.0/routed", json={"name": "x"})
    app.openapi()
    del addon

    shutil.rmtree(addons_dir / "foo" / "1.0.0")
    del (await unload(app))[:]
    await asyncio.sleep(0)  # the loop drops its callbacks of the finished task
    gc.collect()
    assert [ref() for ref in refs] == [None, None, None]
    assert not [m for m in sys.modules if m.startswith(namespace)]  # with -package


async def test_without_teardown_needs_restart(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing could stop what its setup started: it runs until a restart"""
    make_addon(addons_dir, "old", "1.0.0", teardown=False)
    AddonLibrary.getinstance().__init__()  # type: ignore[misc]
    old = AddonLibrary.addon("old", "1.0.0")
    assert not old.supports_teardown
    assert await lifespan.run_addon_hook(old, "setup") is None
    lifespan.init_addon_version_endpoints(app, old)
    restarts: list[str] = []

    async def require_server_restart(_user, message: str) -> None:
        restarts.append(message)

    monkeypatch.setattr(lifespan, "require_server_restart", require_server_restart)
    shutil.rmtree(addons_dir / "old")
    await unload(app)

    assert restarts == ["Restart the server to stop old 1.0.0."]
    assert "old" not in AddonLibrary.getinstance()  # no longer offered
    assert not old.worker.done()  # left as it was until the restart
    assert TestClient(app).get("/api/addons/old/1.0.0/hello").status_code == 200


async def test_teardown_failure_needs_restart(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    restarts: list[str] = []

    async def require_server_restart(_user, message: str) -> None:
        restarts.append(message)

    async def fail() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(lifespan, "require_server_restart", require_server_restart)
    monkeypatch.setattr(AddonLibrary.addon("bar", "2.0.0"), "teardown", fail)
    shutil.rmtree(addons_dir / "bar")
    await unload(app)
    assert restarts == ["Restart the server to stop bar 2.0.0."]


async def test_openapi_rebuilt(addons_dir: Path, app: FastAPI) -> None:
    app.openapi()
    shutil.rmtree(addons_dir / "bar")
    await unload(app)
    assert app.openapi_schema is None


async def test_partial_handler_unsubscribed(addons_dir: Path, app: FastAPI) -> None:
    addon = AddonLibrary.addon("bar", "2.0.0")
    EventStream.subscribe("x", functools.partial(addon.on_event))  # type: ignore
    shutil.rmtree(addons_dir / "bar")
    await unload(app)
    assert "x" not in EventStream.local_hooks


async def test_broken_record_dropped(addons_dir: Path, app: FastAPI) -> None:
    (addons_dir / "foo" / "1.2.0").mkdir()
    AddonLibrary.unload_addon("foo", "1.2.0", reason={"error": "boom"})
    AddonLibrary.unload_addon("foo", "1.3.0", reason={"error": "gone"})
    await unload(app)
    assert AddonLibrary.is_broken("foo", "1.2.0")  # still on disk
    assert not AddonLibrary.is_broken("foo", "1.3.0")


async def test_heartbeat_after_unload(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.rmtree(addons_dir / "foo" / "1.0.0")
    await unload(app)
    monkeypatch.setattr(replica_heartbeat, "is_ready", lambda: True)
    info = replica_heartbeat.ReplicaHeartbeat().get_info()
    assert info.addons == {"bar": ["2.0.0"], "foo": ["1.1.0"]}
    assert info.broken == {}


async def test_reinstall_needs_restart(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deleted version's modules are still imported: no hot load"""
    dispatched: list[str] = []

    async def dispatch(topic: str, **kwargs: Any) -> str:
        dispatched.append(topic)
        return "id"

    shutil.rmtree(addons_dir / "foo" / "1.0.0")
    await unload(app)
    make_addon(addons_dir, "foo", "1.0.0")

    monkeypatch.setattr(installer.EventStream, "dispatch", dispatch)
    monkeypatch.setattr(installer, "get_addons_dir", lambda: str(addons_dir))
    worker = installer.BackgroundInstaller()
    await worker.activate_addon(AddonZipInfo(name="foo", version="1.0.0"), False)
    assert dispatched == []
    assert worker.restart_needed


async def test_failure_requires_restart(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    restarts: list[str] = []

    async def require_server_restart(_user, message: str) -> None:
        restarts.append(message)

    def boom(addon) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(lifespan, "require_server_restart", require_server_restart)
    monkeypatch.setattr(lifespan, "unsubscribe_addon_hooks", boom)
    shutil.rmtree(addons_dir / "bar")
    await unload(app)
    assert len(restarts) == 1


def replica(ready: bool = True, addons: dict[str, list[str]] | None = None):
    return ReplicaInfo(
        id="x", hostname="h", version="1", boot_time=0, ready=ready, addons=addons or {}
    )


def test_unloaded_everywhere() -> None:
    a = replica(addons={"core": ["1.0"]})
    b = replica(addons={"core": ["1.0", "1.1"]})
    starting = replica(ready=False, addons={"core": ["1.1"]})
    assert ServerReplicas.unloaded_everywhere([a, starting], "core", "1.1")
    assert not ServerReplicas.unloaded_everywhere([a, b], "core", "1.1")
    assert not ServerReplicas.unloaded_everywhere([a], "core")
    assert ServerReplicas.unloaded_everywhere([replica()], "core")
    assert not ServerReplicas.unloaded_everywhere([starting], "core", "1.1")


async def test_delete_endpoint(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from api.addons import delete_addon

    dispatched: list[tuple[str, dict[str, Any]]] = []

    async def dispatch(topic: str, **kwargs: Any) -> str:
        dispatched.append((topic, kwargs["summary"]))
        return "id"

    monkeypatch.setattr(delete_addon.EventStream, "dispatch", dispatch)
    admin: Any = SimpleNamespace(is_admin=True)
    request: Any = SimpleNamespace(app=app)

    await delete_addon.delete_addon_version(admin, request, "foo", "1.0.0")
    assert not (addons_dir / "foo" / "1.0.0").exists()
    assert list(AddonLibrary.getinstance()["foo"].versions) == ["1.1.0"]
    assert dispatched == [("addon.hot_unload", {"name": "foo", "version": "1.0.0"})]

    await delete_addon.delete_addon(admin, request, "bar")
    assert "bar" not in AddonLibrary.getinstance()
    assert dispatched[-1] == ("addon.hot_unload", {"name": "bar", "version": None})

    # the last version takes the addon directory with it
    await delete_addon.delete_addon_version(admin, request, "foo", "1.1.0")
    assert not (addons_dir / "foo").exists()
    assert "foo" not in AddonLibrary.getinstance()
    assert TestClient(app).get("/api/addons/foo/1.1.0/hello").status_code == 404


async def test_still_running_reported(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version without teardown fails the event instead of passing as unloaded"""
    make_addon(addons_dir, "old", "1.0.0", teardown=False)
    AddonLibrary.getinstance().__init__()  # type: ignore[misc]
    monkeypatch.setattr(lifespan, "require_server_restart", _no_op_restart)
    shutil.rmtree(addons_dir / "old")
    await unload(app)

    monkeypatch.setattr(replica_heartbeat, "is_ready", lambda: True)
    info = replica_heartbeat.ReplicaHeartbeat().get_info()
    assert info.still_running == {"old": ["1.0.0"]}
    assert "old" not in info.addons

    updates: list[dict[str, Any]] = []

    async def iter_replicas():
        yield info

    async def update(event_id: str, **kwargs: Any) -> None:
        updates.append(kwargs)

    async def beat() -> None:
        pass

    monkeypatch.setattr(ServerReplicas, "iter", iter_replicas)
    monkeypatch.setattr(lifespan.EventStream, "update", update)
    monkeypatch.setattr(lifespan.replica_heartbeat, "beat", beat)
    event: Any = SimpleNamespace(id="e", summary={"name": "old", "version": "1.0.0"})
    await lifespan.confirm_hot_unload(event)
    assert [u["status"] for u in updates] == ["failed"]
    assert info.hostname in updates[0]["description"]


async def _no_op_restart(_user, message: str) -> None:
    pass


async def test_broken_addon_kept_and_delete_broadcast(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All versions failed setup here: still listed, and deleting it reaches the
    replicas where it loaded"""
    from api.addons import delete_addon

    for version in ("1.0.0", "1.1.0"):
        AddonLibrary.unload_addon("foo", version, reason={"error": "setup failed"})
    assert not AddonLibrary.getinstance()["foo"].versions

    await unload(app)  # any scan, e.g. after another addon's delete
    assert "foo" in AddonLibrary.getinstance()  # files remain: still listed

    dispatched: list[dict[str, Any]] = []

    async def dispatch(topic: str, **kwargs: Any) -> str:
        dispatched.append(kwargs["summary"])
        return "id"

    monkeypatch.setattr(delete_addon.EventStream, "dispatch", dispatch)
    admin: Any = SimpleNamespace(is_admin=True)
    request: Any = SimpleNamespace(app=app)
    await delete_addon.delete_addon(admin, request, "foo")
    assert dispatched == [{"name": "foo", "version": None}]
    assert "foo" not in AddonLibrary.getinstance()

    # a missing addon changes nothing, so nothing is broadcast
    with pytest.raises(delete_addon.NotFoundException):
        await delete_addon.delete_addon(admin, request, "foo")
    assert len(dispatched) == 1


def test_still_running_on() -> None:
    a = replica(addons={"core": ["1.0"]})
    b = replica()
    b.still_running = {"core": ["1.1"]}
    starting = replica(ready=False)
    starting.still_running = {"core": ["1.1"]}
    assert ServerReplicas.still_running_on([a, b, starting], "core", "1.1") == ["h"]
    assert ServerReplicas.still_running_on([a, b], "core") == ["h"]
    assert ServerReplicas.still_running_on([a, b], "core", "1.0") == []

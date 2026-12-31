"""Loading addon versions installed after startup (hot-load)."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ayon_server.addons import BaseServerAddon, activation
from ayon_server.addons.library import AddonLibrary
from ayon_server.api import lifespan
from ayon_server.background import replica_heartbeat

pytestmark = pytest.mark.anyio

SERVER = """
from ayon_server.addons import BaseServerAddon


class Addon(BaseServerAddon):
    def initialize(self):
        self.add_endpoint("hello", self.hello, method="GET")

    async def hello(self):
        return {{"version": self.version}}

    def setup(self):
        {setup}
"""


def make_addon(
    root: Path, name: str, version: str, setup: str = "pass", legacy: bool = False
) -> None:
    vdir = root / name / version
    if legacy:
        vdir.mkdir(parents=True)
        (vdir / "__init__.py").write_text("")
        return
    (vdir / "server").mkdir(parents=True)
    (vdir / "package.py").write_text(f"name = {name!r}\nversion = {version!r}\n")
    (vdir / "server" / "__init__.py").write_text(SERVER.format(setup=setup))


@pytest.fixture
def addons_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(AddonLibrary, "get_addons_dir", lambda self: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "_instance", None)

    async def no_redis() -> None:
        AddonLibrary.clear_active_versions_cache()

    monkeypatch.setattr(AddonLibrary, "clear_addon_list_cache", no_redis)
    make_addon(tmp_path, "foo", "1.0.0")
    yield tmp_path


@pytest.fixture
def restarts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def require_server_restart(_user, message: str) -> None:
        calls.append(message)

    monkeypatch.setattr(lifespan, "require_server_restart", require_server_restart)
    return calls


@pytest.fixture
def app(addons_dir: Path, restarts: list[str]) -> FastAPI:
    app = FastAPI()
    lifespan.init_addon_endpoints(app)
    return app


load = lifespan.load_new_addon_versions


async def test_new_version_of_existing_addon(addons_dir: Path, app: FastAPI) -> None:
    make_addon(addons_dir, "foo", "1.1.0")
    await load(app)

    definition = AddonLibrary.getinstance()["foo"]
    assert list(definition.versions) == ["1.0.0", "1.1.0"]
    client = TestClient(app)
    assert client.get("/api/addons/foo/1.1.0/hello").json() == {"version": "1.1.0"}
    assert client.get("/api/addons/foo/1.0.0/hello").json() == {"version": "1.0.0"}


async def test_older_version_is_sorted(addons_dir: Path, app: FastAPI) -> None:
    make_addon(addons_dir, "foo", "0.9.0")
    await load(app)
    assert list(AddonLibrary.getinstance()["foo"].versions) == ["0.9.0", "1.0.0"]


async def test_completely_new_addon(addons_dir: Path, app: FastAPI) -> None:
    make_addon(addons_dir, "bar", "2.0.0")
    await load(app)
    assert "bar" in AddonLibrary.getinstance()
    res = TestClient(app).get("/api/addons/bar/2.0.0/hello")
    assert res.json() == {"version": "2.0.0"}


async def test_two_versions_of_new_addon(addons_dir: Path, app: FastAPI) -> None:
    make_addon(addons_dir, "bar", "2.0.0")
    make_addon(addons_dir, "bar", "2.1.0")
    await load(app)
    client = TestClient(app)
    for version in ("2.0.0", "2.1.0"):
        res = client.get(f"/api/addons/bar/{version}/hello")
        assert res.json() == {"version": version}


async def test_idempotent(addons_dir: Path, app: FastAPI) -> None:
    make_addon(addons_dir, "foo", "1.1.0")
    await load(app)
    routes = len(app.router.routes)
    await load(app)
    assert len(app.router.routes) == routes


async def test_not_an_addon_yet(addons_dir: Path, app: FastAPI) -> None:
    (addons_dir / "foo" / "1.1.0").mkdir()  # e.g. still being unpacked
    await load(app)
    make_addon(addons_dir, "foo", "1.1.0")
    await load(app)
    assert "1.1.0" in AddonLibrary.getinstance()["foo"].versions


@pytest.mark.parametrize(
    "setup",
    ["raise RuntimeError('boom')", "self.request_server_restart()"],
)
async def test_failure_unloads(
    addons_dir: Path, app: FastAPI, restarts: list[str], setup: str
) -> None:
    make_addon(addons_dir, "foo", "1.1.0", setup=setup)
    routes = len(app.router.routes)
    await load(app)
    assert "1.1.0" not in AddonLibrary.getinstance()["foo"].versions
    assert AddonLibrary.is_broken("foo", "1.1.0")
    assert len(app.router.routes) == routes
    assert len(restarts) == 1

    await load(app)  # a failed version is not retried
    assert len(restarts) == 1


async def test_failed_routes_are_removed(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_after_route(target_app, addon) -> None:
        target_app.add_api_route("/x", lambda: None)
        raise RuntimeError("bad route")

    monkeypatch.setattr(lifespan, "init_addon_version_endpoints", fail_after_route)
    make_addon(addons_dir, "foo", "1.1.0")
    routes = len(app.router.routes)
    await load(app)
    assert len(app.router.routes) == routes
    assert AddonLibrary.is_broken("foo", "1.1.0")


async def test_failure_in_heartbeat(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_addon(addons_dir, "foo", "1.1.0", setup="raise RuntimeError('boom')")
    await load(app)

    monkeypatch.setattr(replica_heartbeat, "is_ready", lambda: True)
    info = replica_heartbeat.ReplicaHeartbeat().get_info()
    assert info.addons["foo"] == ["1.0.0"]
    assert info.broken == {"foo": {"1.1.0": "boom"}}


@pytest.mark.parametrize("name", ["foo", "bar"])
async def test_legacy_rejected(
    addons_dir: Path, app: FastAPI, restarts: list[str], name: str
) -> None:
    make_addon(addons_dir, name, "1.1.0", legacy=True)
    await load(app)
    assert AddonLibrary.is_broken(name, "1.1.0")
    assert len(restarts) == 1


async def test_activation_waits_for_setup(
    addons_dir: Path, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def active_versions(self) -> dict[str, dict[str, str | None]]:
        return {"foo": {"production": "1.1.0"}}

    async def setup(self) -> None:
        await activation.sync_addon_activation()  # e.g. the periodic one
        calls.append("setup")

    async def on_change(self, variants: list[str]) -> None:
        calls.append(f"activated {variants}")

    monkeypatch.setattr(activation, "_state", {})
    monkeypatch.setattr(AddonLibrary, "get_active_versions", active_versions)
    monkeypatch.setattr(BaseServerAddon, "pre_setup", setup)
    monkeypatch.setattr(BaseServerAddon, "on_bundle_status_change", on_change)

    make_addon(addons_dir, "foo", "1.1.0")
    await load(app)
    assert calls == ["setup"]
    await activation.sync_addon_activation()
    assert calls == ["setup", "activated ['production']"]

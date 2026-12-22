"""Auto-update puts confirmed addon versions into the production bundle."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from ayon_server.addons.library import AddonLibrary
from ayon_server.config import ayonconfig
from maintenance.tasks import auto_update
from tests.unit.test_addon_load_version import make_addon

pytestmark = pytest.mark.anyio


class FakePostgres:
    def __init__(self, addons: dict[str, str]) -> None:
        self.addons = addons
        self.written: list[dict[str, str]] = []

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any]:
        return {"name": "prod", "addons": self.addons}

    async def execute(self, query: str, addons: dict[str, str], *args: Any) -> None:
        self.written.append(addons)


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(ayonconfig, "addons_dir", str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "get_addons_dir", lambda self: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "_instance", None)

    async def noop(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(AddonLibrary, "clear_addon_list_cache", noop)
    monkeypatch.setattr(auto_update.EventStream, "dispatch", noop)
    db = FakePostgres({"foo": "1.0.0"})
    monkeypatch.setattr(auto_update, "Postgres", db)
    migrations: list[tuple[str, str]] = []

    async def migrate(source_addon, target_addon, **kwargs: Any) -> list[Any]:
        migrations.append((source_addon.version, target_addon.version))
        return []

    monkeypatch.setattr(auto_update, "migrate_addon_settings", migrate)

    make_addon(tmp_path, "foo", "1.0.0")
    # A long-running maintenance process scanned the disk before the install
    AddonLibrary.getinstance()
    make_addon(tmp_path, "foo", "1.1.0")
    return {"db": db, "migrations": migrations, "monkeypatch": monkeypatch}


async def test_update_bundle_with_new_version(setup: dict[str, Any]) -> None:
    await auto_update.update_production_bundle({("foo", "1.1.0")})
    assert setup["migrations"] == [("1.0.0", "1.1.0")]
    assert setup["db"].written == [{"foo": "1.1.0"}]


async def test_failed_migration_keeps_old_version(setup: dict[str, Any]) -> None:
    async def fail(**kwargs: Any) -> None:
        raise RuntimeError("boom")

    setup["monkeypatch"].setattr(auto_update, "migrate_addon_settings", fail)
    await auto_update.update_production_bundle({("foo", "1.1.0")})
    assert setup["db"].written == []

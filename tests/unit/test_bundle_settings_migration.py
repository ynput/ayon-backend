"""Migrating settings between bundles reports changes of every addon.

Listeners of `settings.changed` (e.g. the simple actions cache) rely on
these events. When only the last addon's events were dispatched, actions
built from default settings during the migration stayed cached.
"""

from contextlib import asynccontextmanager
from typing import Any

import pytest

from api.bundles import migration
from ayon_server.addons.library import AddonLibrary

pytestmark = pytest.mark.anyio


class FakeAddon:
    def __init__(self, name: str, version: str) -> None:
        self.name = name
        self.version = version


class FakePostgres:
    @asynccontextmanager
    async def transaction(self):
        yield


@pytest.fixture
def dispatched(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    async def get_bundles_addons(
        source_bundle: str, target_bundle: str
    ) -> tuple[dict[str, str], dict[str, str]]:
        return (
            {"applications": "1.4.10", "core": "1.10.13", "the_line": "1.2.1"},
            {"applications": "1.4.10", "core": "1.10.13", "the_line": "1.2.1"},
        )

    async def migrate_addon_settings(
        source_addon: FakeAddon,
        target_addon: FakeAddon,
        source_variant: str,
        target_variant: str,
        with_projects: bool,
    ) -> list[dict[str, Any]]:
        return [
            {
                "description": f"{target_addon.name} studio overrides changed",
                "summary": {
                    "addon_name": target_addon.name,
                    "addon_version": target_addon.version,
                    "variant": target_variant,
                },
            }
        ]

    events: list[dict[str, Any]] = []

    async def dispatch_events(
        batch: list[dict[str, Any]], user_name: str | None
    ) -> None:
        events.extend(batch)

    def run_in_background(coro: Any) -> None:
        # Run the dispatch right away instead of in a background task
        try:
            coro.send(None)
        except StopIteration:
            pass

    monkeypatch.setattr(migration, "Postgres", FakePostgres())
    monkeypatch.setattr(migration, "_get_bundles_addons", get_bundles_addons)
    monkeypatch.setattr(
        AddonLibrary,
        "addon",
        staticmethod(lambda name, version: FakeAddon(name, version)),
    )
    monkeypatch.setattr(migration, "migrate_addon_settings", migrate_addon_settings)

    monkeypatch.setattr(migration, "dispatch_settings_events", dispatch_events)
    monkeypatch.setattr(migration, "create_background_task", run_in_background)
    return events


async def test_events_of_all_addons_are_dispatched(
    dispatched: list[dict[str, Any]],
) -> None:
    await migration.migrate_settings(
        source_bundle="staging-bundle",
        target_bundle="new-bundle",
        source_variant="staging",
        target_variant="production",
        with_projects=True,
        user_name="admin",
    )

    addons = sorted(e["summary"]["addon_name"] for e in dispatched)
    assert addons == ["applications", "core", "the_line"]
    assert all(e["summary"]["variant"] == "production" for e in dispatched)

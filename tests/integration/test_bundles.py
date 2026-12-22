"""Bundle changes are atomic and announced after the commit.

Changes of the production and staging bundles are always rolled back,
so the bundles in the database are not affected.
"""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from ayon_server.lib.postgres import Postgres

ADMIN: Any = SimpleNamespace(name="admin", is_admin=True)
NAME = f"test_{uuid4().hex[:8]}"
ADDON = f"test_addon_{uuid4().hex[:8]}"


class Rollback(Exception):
    pass


@pytest.fixture
def events(run, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Dispatched events: topic, whether it was sent within a transaction"""
    from ayon_server.addons import AddonLibrary
    from ayon_server.events import EventStream

    result: list[tuple[str, bool]] = []

    async def dispatch(topic: str, **kwargs: Any) -> None:
        result.append((topic, await Postgres.is_in_transaction()))

    async def redis_down() -> None:
        raise ConnectionError("Redis is not available")

    monkeypatch.setattr(EventStream, "dispatch", dispatch)
    # Must not prevent sending the events
    monkeypatch.setattr(AddonLibrary, "clear_addon_list_cache", redis_down)
    return result


async def _insert(addons: dict[str, str], **flags: bool) -> None:
    for flag in flags:
        await Postgres.execute(f"UPDATE bundles SET {flag} = FALSE WHERE {flag}")
    await Postgres.execute(
        """
        INSERT INTO bundles (name, data, is_production, is_staging, is_dev)
        VALUES ($1, $2, $3, $4, $5)
        """,
        NAME,
        {"addons": addons},
        *(flags.get(f, False) for f in ("is_production", "is_staging", "is_dev")),
    )


def test_events_are_sent_after_commit(run, events) -> None:
    from api.bundles.bundles import _create_new_bundle, delete_bundle, update_bundle
    from api.bundles.models import BundleModel, BundlePatchModel

    async def main() -> None:
        try:
            async with Postgres.transaction():
                await _create_new_bundle(BundleModel(name=NAME, is_dev=True))
                patch = BundlePatchModel(description="Changed")
                await update_bundle(NAME, patch, ADMIN, build=None, force=True)
                assert events == []
        finally:
            await delete_bundle(NAME)
        await delete_bundle(NAME)  # does not exist anymore

    run(main())
    assert events == [
        ("bundle.created", False),
        ("bundle.updated", False),
        ("bundle.deleted", False),
    ]


def test_promote(run, events, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.bundles import actions, bundles
    from api.bundles.bundles import BundleActionModel, bundle_actions
    from ayon_server.exceptions import BadRequestException, ForbiddenException

    settings_query = """
        SELECT data FROM settings
        WHERE addon_name = $1 AND variant = 'production'
    """
    action = BundleActionModel(action="promote")
    user: Any = SimpleNamespace(name="user", is_admin=False)

    async def valid(bundle: Any) -> Any:
        return SimpleNamespace(success=True)

    async def no_projects() -> list[Any]:
        return []

    # The project list is cached in Redis
    monkeypatch.setattr(actions, "get_project_list", no_projects)

    async def main() -> None:
        async with Postgres.transaction():
            await _insert({ADDON: "1.0.0"}, is_staging=True)
            await Postgres.execute(
                """
                INSERT INTO settings (addon_name, addon_version, variant, data)
                VALUES ($1, '1.0.0', 'staging', '{"a": 1}'::jsonb)
                """,
                ADDON,
            )
            with pytest.raises(ForbiddenException):
                await bundle_actions(NAME, action, user)
            with pytest.raises(BadRequestException):
                await bundle_actions(NAME, action, ADMIN)  # addon not installed
            assert not await Postgres.fetch(settings_query, ADDON)

            monkeypatch.setattr(bundles, "check_bundle", valid)

            await bundle_actions(NAME, action, ADMIN)
            res = await Postgres.fetch("SELECT name FROM bundles WHERE is_production")
            assert [r["name"] for r in res] == [NAME]
            res = await Postgres.fetch(settings_query, ADDON)
            assert [r["data"] for r in res] == [{"a": 1}]
            raise Rollback

    with pytest.raises(Rollback):
        run(main())
    assert events == []


def test_failed_settings_migration_fails_the_update(
    run, events, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.bundles import bundles
    from api.bundles.models import BundlePatchModel
    from ayon_server.addons import AddonLibrary

    migrated: list[str] = []

    async def migrate(*args: Any, target_variant: str, **kwargs: Any) -> list[Any]:
        migrated.append(target_variant)
        if target_variant == "staging":
            raise RuntimeError("boom")
        return []

    monkeypatch.setattr(bundles, "migrate_server_addon_settings", migrate)
    monkeypatch.setattr(AddonLibrary, "is_broken", lambda *args: True)
    monkeypatch.setattr(
        AddonLibrary, "get", lambda *args: SimpleNamespace(addon_type="server")
    )

    async def main() -> None:
        async with Postgres.transaction():
            await _insert({ADDON: "1.0.0"}, is_production=True, is_staging=True)
            await bundles.update_bundle(
                NAME,
                BundlePatchModel(addons={ADDON: "1.1.0"}),
                ADMIN,
                build=None,
                force=True,
            )

    with pytest.raises(RuntimeError, match="boom"):
        run(main())
    assert migrated == ["production", "staging"]
    assert events == []


def test_archived_dev_bundle_is_not_active(run) -> None:
    from ayon_server.addons import AddonLibrary

    library = AddonLibrary.__new__(AddonLibrary)
    library.data = {ADDON: SimpleNamespace()}  # type: ignore[dict-item]

    async def main() -> None:
        async with Postgres.transaction():
            await _insert({ADDON: "1.0.0"}, is_dev=True)
            versions = await library.get_active_versions()
            assert versions[ADDON][NAME] == "1.0.0"

            await Postgres.execute(
                "UPDATE bundles SET is_archived = TRUE WHERE name = $1", NAME
            )
            versions = await library.get_active_versions()
            assert NAME not in versions[ADDON]
            raise Rollback

    with pytest.raises(Rollback):
        run(main())


def test_failed_conversion_keeps_settings(run) -> None:
    from ayon_server.addons.addon import BaseServerAddon
    from ayon_server.exceptions import AyonException
    from ayon_server.helpers.migrate_addon_settings import migrate_addon_settings

    class Addon(BaseServerAddon):
        def __init__(self, version: str) -> None:
            self.name = ADDON
            self.version = version
            self.definition = definition

        async def convert_settings_overrides(
            self, source_version: str, overrides: dict[str, Any]
        ) -> Any:
            overrides.clear()  # converters may modify the data
            raise KeyError("boom")

    definition: Any = SimpleNamespace(name=ADDON)
    source, target = Addon("1.0.0"), Addon("1.1.0")
    definition.get = {"1.0.0": source, "1.1.0": target}.get

    async def main() -> None:
        async with Postgres.transaction():
            # Nothing to convert, nothing to lose
            await migrate_addon_settings(source, target, with_projects=False)

            await Postgres.execute(
                """
                INSERT INTO settings (addon_name, addon_version, variant, data)
                VALUES ($1, '1.0.0', 'production', '{"a": 1}'::jsonb),
                       ($1, '1.1.0', 'production', '{"b": 1}'::jsonb)
                """,
                ADDON,
            )
            # Settings pages still fall back to the defaults
            assert await source.get_studio_overrides(as_version="1.1.0") == {}

            with pytest.raises(AyonException, match="boom"):
                await migrate_addon_settings(source, target, with_projects=False)
            res = await Postgres.fetch(
                "SELECT data FROM settings WHERE addon_name = $1"
                " AND addon_version = '1.1.0'",
                ADDON,
            )
            assert [r["data"] for r in res] == [{"b": 1}]
            raise Rollback

    with pytest.raises(Rollback):
        run(main())


def test_settings_migration_blocks_project_deletion(
    run, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ayon_server.helpers import migrate_addon_settings as module
    from ayon_server.helpers.project_list import PROJECT_SCHEMAS_LOCK

    locked: list[bool] = []

    async def no_overrides(**kwargs: Any) -> dict[str, Any]:
        return {}

    async def project_list() -> list[Any]:
        # Project deletion takes the exclusive lock, using another connection
        async with Postgres.transaction(force_new=True) as conn:
            locked.append(
                not await conn.fetchval(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                    PROJECT_SCHEMAS_LOCK,
                )
            )
        return []

    monkeypatch.setattr(module, "get_project_list", project_list)
    addon: Any = SimpleNamespace(
        name=ADDON, version="1.0.0", get_studio_overrides=no_overrides
    )
    run(module.migrate_addon_settings(addon, addon))
    assert locked == [True]


def test_auto_update_rolls_back_failed_migration(
    run, events, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ayon_server.addons import AddonLibrary
    from maintenance.tasks import auto_update

    good, bad = f"{ADDON}_b", f"{ADDON}_a"  # the failing one goes first

    async def migrate(target_addon: Any, **kwargs: Any) -> list[Any]:
        await Postgres.execute(
            """
            INSERT INTO settings (addon_name, addon_version, variant)
            VALUES ($1, '1.1.0', 'production')
            """,
            target_addon.name,
        )
        if target_addon.name == bad:
            await Postgres.execute("SELECT 1 / 0")
        return []

    async def noop() -> None:
        pass

    def addon(name: str, version: str) -> Any:
        return SimpleNamespace(name=name, version=version)

    library = SimpleNamespace(addon=addon)
    downloaded = [(good, "1.0.0"), (bad, "1.0.0")]
    monkeypatch.setattr(AddonLibrary, "getinstance", lambda: library)
    monkeypatch.setattr(AddonLibrary, "clear_addon_list_cache", noop)
    monkeypatch.setattr(auto_update, "get_downloaded_addons", lambda: downloaded)
    monkeypatch.setattr(auto_update, "migrate_addon_settings", migrate)

    async def main() -> None:
        async with Postgres.transaction():
            await _insert({good: "1.0.0", bad: "1.0.0"}, is_production=True)
            await auto_update.update_production_bundle(
                {(good, "1.1.0"), (bad, "1.1.0")}
            )
            row = await Postgres.fetchrow(
                "SELECT data->'addons' AS addons FROM bundles WHERE is_production"
            )
            assert row["addons"] == {good: "1.1.0", bad: "1.0.0"}
            res = await Postgres.fetch(
                "SELECT addon_name FROM settings WHERE addon_name = ANY($1)",
                [good, bad],
            )
            assert [r["addon_name"] for r in res] == [good]
            raise Rollback

    with pytest.raises(Rollback):
        run(main())

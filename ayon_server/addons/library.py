import os
import time
from collections.abc import ItemsView
from typing import Any

from ayon_server.addons.addon import BaseServerAddon
from ayon_server.addons.definition import ServerAddonDefinition, sorted_versions
from ayon_server.config import ayonconfig, get_addons_dir
from ayon_server.deprecations import get_deprecations, split_addon_path
from ayon_server.exceptions import NotFoundException
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis
from ayon_server.logging import log_traceback, logger

# {addon name: {variant: version}}
ActiveVersions = dict[str, dict[str, str | None]]


class AddonLibrary:
    ADDONS_DIR = ayonconfig.addons_dir
    _instance = None

    # How long the versions selected by the bundles are kept for variant
    # lookups, should a change of the bundles not be announced
    ACTIVE_VERSIONS_TTL = 10

    @staticmethod
    async def clear_addon_list_cache():
        AddonLibrary.clear_active_versions_cache()
        await Redis.delete_ns("addon-list")
        await Redis.delete_ns("all-settings")

    @classmethod
    def clear_active_versions_cache(cls) -> None:
        """Forget the versions kept for variant lookups (on this instance)."""
        if cls._instance is not None:
            cls._instance._active_versions = None

    @classmethod
    def getinstance(cls) -> "AddonLibrary":
        if cls._instance is None:
            cls._instance = AddonLibrary()
        return cls._instance

    def __init__(self) -> None:
        self.data: dict[str, ServerAddonDefinition] = {}
        self.broken_addons: dict[tuple[str, str], dict[str, str]] = {}
        self._active_versions: tuple[float, ActiveVersions] | None = None
        self.restart_requested = False
        # Version directories this process tried to load (they are not retried)
        self.known_dirs: set[str] = set()
        # Deleted versions that could not be stopped: they run until a restart
        self.still_running: set[tuple[str, str]] = set()
        addons_dir = self.get_addons_dir()
        if addons_dir is None:
            logger.error(f"Addons directory does not exist: {addons_dir}")
            return None

        for addon_name in sorted(os.listdir(addons_dir)):
            # ignore hidden directories (such as .git)
            if addon_name.startswith("."):
                continue

            addon_dir = os.path.join(addons_dir, addon_name)
            if not os.path.isdir(addon_dir):
                continue

            try:
                definition = ServerAddonDefinition(self, addon_dir)
            except Exception:
                log_traceback(f"Unable to initialize {addon_dir}")
                continue
            if not definition.versions:
                continue

            self.data[definition.name] = definition
            if definition.restart_requested:
                self.restart_requested = True

        self.log_deprecations()

    @classmethod
    def new_version_dirs(cls) -> list[tuple[str, str]]:
        """(addon name, version directory name) added since they were scanned"""
        instance = cls.getinstance()
        if (addons_dir := instance.get_addons_dir()) is None:
            return []
        result = []
        for addon_name in sorted(os.listdir(addons_dir)):
            addon_dir = os.path.join(addons_dir, addon_name)
            if addon_name.startswith(".") or not os.path.isdir(addon_dir):
                continue
            for version_name in sorted_versions(os.listdir(addon_dir)):
                version_dir = os.path.join(addon_dir, version_name)
                if version_dir not in instance.known_dirs and os.path.isdir(
                    version_dir
                ):
                    result.append((addon_name, version_name))
        return result

    @classmethod
    def load_version(cls, addon_name: str, version_name: str) -> BaseServerAddon | None:
        """Load an addon version installed after startup.

        A new addon gets its definition, otherwise the version is added
        to the existing one. None if the directory is not an addon (yet).
        Raises on failure; a failed directory is not tried again.
        """
        instance = cls.getinstance()
        if (addons_dir := instance.get_addons_dir()) is None:
            raise NotFoundException("Addons directory does not exist")
        addon_dir = os.path.join(addons_dir, addon_name)
        version_dir = os.path.join(addon_dir, version_name)
        definition = instance.data.get(addon_name) or ServerAddonDefinition(
            instance, addon_dir, scan=False
        )
        instance.known_dirs.add(version_dir)
        if (addon := definition.load_version(version_dir)) is None:
            instance.known_dirs.discard(version_dir)  # may be still unpacking
            return None
        instance.data[addon_name] = definition
        instance.broken_addons.pop((addon_name, addon.version), None)
        cls.clear_active_versions_cache()
        return addon

    @classmethod
    def unload_removed_versions(cls) -> list[BaseServerAddon]:
        """Unload the versions whose directory was deleted, return them.

        An addon left without versions is forgotten. Broken records of
        deleted versions are dropped too. What the versions run (routes,
        event handlers, background work) is stopped by the caller
        (lifespan.unload_removed_addon_versions), which also forgets the
        directory of a version it stopped completely (known_dirs), so it
        can be installed again without a restart.
        """
        instance = cls.getinstance()
        removed: list[BaseServerAddon] = []
        for addon_name, definition in list(instance.data.items()):
            for version, addon in list(definition.versions.items()):
                if os.path.isdir(addon.addon_dir):
                    continue
                logger.debug(f"Unloading deleted addon {addon_name} {version}")
                definition.unload_version(version)
                removed.append(addon)
            # all versions may have failed setup while the addon stays on disk
            if not definition.versions and not os.path.isdir(definition.addon_dir):
                instance.data.pop(addon_name, None)

        addons_dir = instance.get_addons_dir() or ""
        for addon_name, version in list(instance.broken_addons):
            if not os.path.isdir(os.path.join(addons_dir, addon_name, version)):
                instance.broken_addons.pop((addon_name, version), None)

        if removed:
            cls.clear_active_versions_cache()
        return removed

    def log_deprecations(self) -> None:
        """Log a summary of deprecated features used by the addons."""
        addon_deprecations = [
            split
            for record in get_deprecations()
            if (split := split_addon_path(record.path))
        ]
        if not addon_deprecations:
            return
        addon_count = len({split[:2] for split in addon_deprecations})
        logger.warning(
            f"{len(addon_deprecations)} deprecations found "
            f"in {addon_count} addon versions. "
            "See /api/system/deprecations for details"
        )

    def get_addons_dir(self) -> str | None:
        return get_addons_dir()

    @classmethod
    def addon(cls, name: str, version: str) -> BaseServerAddon:
        """Return an instance of the given addon.

        Raise NotFoundException if the addon is not found.
        """

        instance = cls.getinstance()
        if (definition := instance.data.get(name)) is None:
            raise NotFoundException(f"Addon {name} does not exist")
        if (addon := definition.versions.get(version)) is None:
            raise NotFoundException(f"Addon {name} version {version} does not exist")
        return addon

    @classmethod
    def items(cls) -> ItemsView[str, ServerAddonDefinition]:
        instance = cls.getinstance()
        return instance.data.items()

    @classmethod
    def get(cls, key: str, default: Any = None) -> ServerAddonDefinition | None:
        instance = cls.getinstance()
        return instance.data.get(key, default)

    def __getitem__(self, key) -> ServerAddonDefinition:
        return self.data[key]

    def __contains__(self, key) -> bool:
        return key in self.data

    def __iter__(self):
        return iter(self.data)

    async def get_active_versions(self) -> dict[str, dict[str, str | None]]:
        bundles = await Postgres.fetch(
            """
            SELECT name, is_production, is_staging, is_dev, data->'addons' as addons
            FROM public.bundles
            """
        )
        bundles_by_variant: dict[str, dict[str, Any] | None] = {
            "production": None,
            "staging": None,
        }
        for bundle in bundles:
            if bundle["is_dev"]:
                bundles_by_variant[bundle["name"]] = bundle
                continue

            if bundle["is_production"]:
                bundles_by_variant["production"] = bundle

            if bundle["is_staging"]:
                bundles_by_variant["staging"] = bundle

        res: dict[str, dict[str, str | None]] = {}
        for addon_name in self.data.keys():
            addon_info = res.setdefault(addon_name, {})
            for variant, bundle in bundles_by_variant.items():
                addon_version = None
                if bundle is not None:
                    addon_version = bundle["addons"].get(addon_name)
                addon_info[variant] = addon_version
        return res

    async def get_cached_active_versions(self) -> ActiveVersions:
        """Return active versions without asking the database every time.

        For lookups made on every request. The versions are forgotten when
        a bundle changes (see events/default_hooks) and after
        ACTIVE_VERSIONS_TTL at the latest.
        """
        now = time.monotonic()
        cached = self._active_versions
        if cached is None or now - cached[0] > self.ACTIVE_VERSIONS_TTL:
            cached = (now, await self.get_active_versions())
            self._active_versions = cached
        return cached[1]

    async def get_addon_versions_by_variant(
        self, variant: str
    ) -> dict[str, str | None]:
        """Return addon versions for passed variant."""
        active_versions = await self.get_active_versions()
        return {
            addon_name: versions.get(variant)
            for addon_name, versions in active_versions.items()
        }

    async def get_addons_by_variant(
        self, variant: str
    ) -> dict[str, BaseServerAddon | None]:
        """Return addons for passed variant."""
        output: dict[str, BaseServerAddon | None] = {}
        active_versions = await self.get_addon_versions_by_variant(variant)
        for addon_name, addon_version in active_versions.items():
            addon: BaseServerAddon | None = None
            if addon_version:
                try:
                    addon = self[addon_name][addon_version]
                except KeyError:
                    continue
            output[addon_name] = addon
        return output

    async def get_addon_by_variant(
        self, addon_name: str, variant: str
    ) -> BaseServerAddon | None:
        """Return instance of the addon by variant.

        None when the addon is not installed, not in the bundle of the
        variant, or its version in the bundle failed to load.
        """
        definition = self.data.get(addon_name)
        if definition is None:
            return None
        active_versions = await self.get_cached_active_versions()
        addon_version = active_versions.get(addon_name, {}).get(variant)
        if addon_version is None:
            return None
        return definition.get(addon_version)

    async def get_production_addon(self, addon_name: str) -> BaseServerAddon | None:
        """Return a production instance of the addon."""
        return await self.get_addon_by_variant(addon_name, "production")

    async def get_staging_addon(self, addon_name: str) -> BaseServerAddon | None:
        """Return a staging instance of the addon."""
        return await self.get_addon_by_variant(addon_name, "staging")

    @classmethod
    def unload_addon(
        cls, addon_name: str, addon_version: str, reason: dict[str, str] | None = None
    ) -> None:
        instance = cls.getinstance()
        if reason is not None:
            instance.broken_addons[(addon_name, addon_version)] = reason
        definition = instance.data.get(addon_name)
        if definition is None:
            return
        logger.debug(f"Unloading addon {addon_name} {addon_version}")
        definition.unload_version(addon_version)

    @classmethod
    def is_broken(cls, addon_name: str, addon_version: str) -> dict[str, Any] | None:
        instance = cls.getinstance()
        if summary := instance.broken_addons.get((addon_name, addon_version), None):
            return summary
        return None

    def get_broken_versions(self, addon_name: str) -> dict[str, dict[str, str]]:
        return {
            version: summary
            for (name, version), summary in self.broken_addons.items()
            if name == addon_name
        }

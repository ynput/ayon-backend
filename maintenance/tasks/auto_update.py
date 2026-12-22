import asyncio
import sys
import time
from typing import Any

from ayon_server.addons import AddonLibrary
from ayon_server.events import EventStream
from ayon_server.exceptions import NotFoundException
from ayon_server.helpers.cloud import AddonUpdateModel, CloudUtils
from ayon_server.helpers.download_addon import download_addon
from ayon_server.helpers.get_downloaded_addons import get_downloaded_addons
from ayon_server.helpers.migrate_addon_settings import (
    dispatch_settings_events,
    migrate_addon_settings,
)
from ayon_server.helpers.replicas import ServerReplicas
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_traceback, logger
from maintenance.maintenance_task import StudioMaintenanceTask

# Hot load is triggered by an event, give every replica time to pick it up
CONFIRM_TIMEOUT = 120
CONFIRM_INTERVAL = 5


async def get_production_addons() -> dict[str, str]:
    res = await Postgres.fetchrow(
        """
        SELECT data->'addons' AS addons
        FROM public.bundles
        WHERE is_production
        """
    )
    # A deleted addon is reported as missing, so Ynput Cloud offers its download
    downloaded = set(get_downloaded_addons())
    addons = (res and res["addons"]) or {}
    return {k: v for k, v in addons.items() if v and (k, v) in downloaded}


async def download_updates(updates: list[AddonUpdateModel]) -> set[tuple[str, str]]:
    """Download the missing versions, return the updates now on disk."""
    downloaded_addons = get_downloaded_addons()
    for update in updates:
        addon_name, addon_version = update.name, update.version
        if (addon_name, addon_version) in downloaded_addons:
            continue
        try:
            # A new version is hot-loaded by every replica after the install
            await download_addon(
                addon_name=addon_name,
                addon_version=addon_version,
                url=update.url,
                no_queue=True,
            )
        except Exception as e:
            logger.warning(f"Failed to download {addon_name} {addon_version}: {e}")
            continue
        logger.debug(f"Downloaded addon update {addon_name} {addon_version}")
    # A failed unpack doesn't raise, so check the disk
    return {(u.name, u.version) for u in updates} & set(get_downloaded_addons())


async def wait_for_replicas(candidates: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Return the candidates every ready replica has loaded."""
    deadline = time.monotonic() + CONFIRM_TIMEOUT
    while True:
        replicas = [r async for r in ServerReplicas.iter()]
        confirmed = {
            c for c in candidates if ServerReplicas.loaded_everywhere(replicas, *c)
        }
        failed = {
            c for c in candidates if ServerReplicas.broken_on(replicas, *c) is not None
        }
        if confirmed | failed >= candidates or time.monotonic() > deadline:
            for name, version in candidates - confirmed:
                # Next run retries (e.g. after the restart a failed load requested)
                logger.warning(f"Addon {name} {version} not loaded on all replicas")
            return confirmed
        await asyncio.sleep(CONFIRM_INTERVAL)


async def update_production_bundle(confirmed: set[tuple[str, str]]) -> None:
    library = AddonLibrary.getinstance()
    downloaded = set(get_downloaded_addons())
    settings_events: list[dict[str, Any]] = []
    async with Postgres.transaction() as conn:
        res = await Postgres.fetchrow(
            """
            SELECT name, data->'addons' AS addons
            FROM public.bundles WHERE is_production FOR UPDATE
            """
        )
        production_addons = dict((res and res["addons"]) or {})
        changed = []
        for addon_name, addon_version in sorted(confirmed):
            if production_addons.get(addon_name) == addon_version:
                continue
            try:
                addon = library.addon(addon_name, addon_version)
            except NotFoundException:
                # Outside the server (maintenance container) nothing hot-loads it
                if not (loaded := AddonLibrary.load_version(addon_name, addon_version)):
                    continue
                addon = loaded
            current = production_addons.get(addon_name)
            if current and (addon_name, current) not in downloaded:
                # Deleted from disk: no addon to migrate the settings with
                logger.warning(
                    f"{addon_name} {current} is not installed, "
                    f"{addon_version} starts with default settings"
                )
            elif current:
                logger.debug(
                    f"Migrating {addon_name} settings from {current} to {addon_version}"
                )
                try:
                    # Savepoint: a failure must not keep partially migrated
                    # settings or abort the update of the other addons
                    async with conn.transaction():
                        settings_events += await migrate_addon_settings(
                            source_addon=library.addon(addon_name, current),
                            target_addon=addon,
                            source_variant="production",
                            target_variant="production",
                        )
                except Exception as e:
                    log_traceback(f"Error migrating {addon_name} settings")
                    logger.error(f"Unable to migrate {addon_name} settings: {e}")
                    continue
            production_addons[addon_name] = addon_version
            changed.append(f"{addon_name} {addon_version}")

        if not changed:
            return

        if res:
            bundle_name = res["name"]
            await Postgres.execute(
                """
                UPDATE public.bundles
                SET data = jsonb_set(data, '{addons}', $1::jsonb),
                    updated_at = NOW()
                WHERE name = $2
                """,
                production_addons,
                bundle_name,
            )
        else:
            row = await Postgres.fetchrow(
                """
                INSERT INTO public.bundles (name, is_production, data)
                VALUES (
                    concat('InitialBundle_', extract(epoch from now())::int),
                    TRUE,
                    $1
                )
                RETURNING name
                """,
                {
                    "addons": production_addons,
                    "installer_version": None,
                    "dependency_packages": {},
                },
            )
            assert row, "INSERT ... RETURNING returns a row"
            bundle_name = row["name"]

    await AddonLibrary.clear_addon_list_cache()
    await EventStream.dispatch(
        "bundle.updated",
        description=f"Addon updates in {bundle_name}: {', '.join(changed)}",
        summary={
            "name": bundle_name,
            "changedFields": ["addons"],
            "isProduction": True,
        },
    )
    await dispatch_settings_events(settings_events, None)
    logger.info(f"Production bundle updated: {', '.join(changed)}")


class AutoUpdate(StudioMaintenanceTask):
    description = "Checking for updates"

    async def main(self):
        try:
            _ = await CloudUtils.get_api_headers()
        except Exception:
            # not connected to cloud. do nothing
            return

        try:
            # TODO: blacklist from config (not part of the POC)
            updates = await CloudUtils.get_addon_updates(
                await get_production_addons(), blacklist=[]
            )
        except Exception as e:
            logger.debug(f"Failed to get addon updates: {e}")
            return

        if not updates:
            return

        for update in updates:
            logger.debug(f"Addon update available: {update.name} {update.version}")

        if "--dry-run" in sys.argv:
            return

        # Only versions loaded by every replica go to production
        candidates = await download_updates(updates)
        if candidates and (confirmed := await wait_for_replicas(candidates)):
            await update_production_bundle(confirmed)

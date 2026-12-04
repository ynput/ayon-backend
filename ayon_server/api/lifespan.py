import asyncio
import contextlib
import os
import traceback
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ayon_server.addons import AddonLibrary, BaseServerAddon
from ayon_server.api.frontend import init_frontend
from ayon_server.api.messaging import messaging
from ayon_server.api.readiness import set_ready
from ayon_server.api.static import addon_static_router
from ayon_server.api.system import (
    clear_server_restart_required,
    require_server_restart,
)
from ayon_server.background.workers import background_workers
from ayon_server.config import ayonconfig
from ayon_server.events import EventStream
from ayon_server.helpers.cloud import CloudUtils
from ayon_server.helpers.migrate_addon_settings import migrate_addon_settings
from ayon_server.initialize import ayon_init
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_exception, log_traceback, logger
from ayon_server.utils import maybe_run_async, slugify
from maintenance.scheduler import MaintenanceScheduler

if TYPE_CHECKING:
    from fastapi import FastAPI

    from ayon_server.events import EventModel

maintenance_scheduler = MaintenanceScheduler()


async def load_access_groups() -> None:
    """Load access groups from the database."""
    from ayon_server.access.access_groups import AccessGroups

    logger.trace("Loading access groups", nodb=True)

    await AccessGroups.load()
    EventStream.subscribe("access_group.updated", AccessGroups.update_hook, True)
    EventStream.subscribe("access_group.deleted", AccessGroups.update_hook, True)


async def init_trait_definitions() -> None:
    """Reset cached trait definitions and keep them in sync with bundles."""
    from ayon_server.addons.traits import clear_trait_definitions_cache

    # Installed addons may have changed while the server was down
    await clear_trait_definitions_cache()
    EventStream.subscribe("bundle.updated", clear_trait_definitions_cache, True)


def init_addon_endpoints(target_app: "FastAPI") -> None:
    for _, addon_definition in AddonLibrary.items():
        for addon in addon_definition.versions.values():
            init_addon_version_endpoints(target_app, addon)


def init_addon_version_endpoints(target_app: "FastAPI", addon: BaseServerAddon) -> None:
    addon_name, version = addon.definition.name, addon.version
    if hasattr(addon, "ws"):
        target_app.add_api_websocket_route(
            f"/api/addons/{addon_name}/{version}/ws",
            addon.ws,
            name=f"{addon_name}_{version}_ws",
        )

    for router in addon.routers:
        target_app.include_router(
            router,
            prefix=f"/api/addons/{addon_name}/{version}",
            tags=[f"{addon.definition.friendly_name} {version}"],
            include_in_schema=ayonconfig.openapi_include_addon_endpoints,
            generate_unique_id_function=lambda x: slugify(
                f"{addon_name}_{version}_{x.name}", separator="_"
            ),
        )

    for endpoint in addon.endpoints:
        path = endpoint["path"].lstrip("/")
        first_element = path.split("/")[0]
        # TODO: site settings? other routes?
        if first_element in ["settings", "schema", "overrides"]:
            logger.error(f"Unable to assing path to endpoint: {path}")
            continue

        path = f"/api/addons/{addon_name}/{version}/{path}"
        target_app.add_api_route(
            path,
            endpoint["handler"],
            include_in_schema=ayonconfig.openapi_include_addon_endpoints,
            methods=[endpoint["method"]],
            name=endpoint["name"],
            tags=[f"{addon.definition.friendly_name} {version}"],
            operation_id=slugify(
                f"{addon_name}_{version}_{endpoint['name']}",
                separator="_",
            ),
        )

    if addon.endpoints or addon.routers:
        target_app.add_api_route(
            f"/api/addons/{addon_name}/{version}/openapi.json",
            addon.get_openapi,
            include_in_schema=False,
            methods=["GET"],
            name=f"{addon_name}_{version}_openapi",
            operation_id=slugify(f"{addon_name}_{version}_openapi", separator="_"),
        )

        target_app.add_api_route(
            f"/api/addons/{addon_name}/{version}/api-docs",
            addon.get_api_docs,
            include_in_schema=False,
            methods=["GET"],
            name=f"{addon_name}_{version}_docs",
            operation_id=slugify(f"{addon_name}_{version}_api_docs", separator="_"),
        )


async def run_addon_hook(addon: BaseServerAddon, hook: str) -> dict[str, str] | None:
    """Run the addon pre_setup or setup, return the reason when it fails"""
    try:
        await maybe_run_async(getattr(addon, hook))
    except AssertionError as e:
        logger.error(f"Unable to {hook} addon {addon.name} {addon.version}: {e}")
        return {"error": str(e)}
    except Exception as e:
        log_traceback(f"Error during {addon.name} {addon.version} {hook}")
        return {"error": str(e), "traceback": traceback.format_exc()}
    return None


async def load_addon_version(
    target_app: "FastAPI", addon_name: str, version_name: str
) -> None:
    """Load one addon version installed after startup in this process.

    Same steps as the startup: import, pre_setup, setup, endpoints.
    On failure the version is unloaded, its routes removed, the reason
    recorded (replica status) and the error raised. One that requests
    a restart counts as a failure (cannot be loaded live).
    """
    n_routes = len(target_app.router.routes)
    try:
        if (addon := AddonLibrary.load_version(addon_name, version_name)) is None:
            return
        version_name = addon.version
        for hook in ("pre_setup", "setup"):
            assert not addon.restart_requested, f"Restart requested before {hook}"
            await maybe_run_async(getattr(addon, hook))
        assert not addon.restart_requested, "Restart requested during setup"
        init_addon_version_endpoints(target_app, addon)
    except Exception as e:
        del target_app.router.routes[n_routes:]
        reason = {"error": str(e)}
        if not isinstance(e, AssertionError):
            log_traceback(f"Unable to load addon {addon_name} {version_name}")
            reason["traceback"] = traceback.format_exc()
        AddonLibrary.unload_addon(addon_name, version_name, reason=reason)
        raise
    finally:
        await AddonLibrary.clear_addon_list_cache()  # lists broken versions too


_load_lock = asyncio.Lock()


async def load_new_addon_versions(target_app: "FastAPI") -> None:
    """Load the addon versions installed since this process scanned the disk.

    Runs on every addon.hot_load event. The event contents are ignored,
    so a forged event only causes a rescan of the addons directory.
    """
    async with _load_lock:
        for name, version in AddonLibrary.new_version_dirs():
            try:
                await load_addon_version(target_app, name, version)
            except Exception as e:
                # e.g. a legacy addon or one requesting a restart
                logger.warning(f"Unable to load addon {name} {version} live: {e}")
                await require_server_restart(
                    None, f"Restart the server to load addon {name} {version}"
                )


def init_addon_static(target_app: "FastAPI") -> None:
    """Serve static files for addon frontends."""

    target_app.include_router(addon_static_router)


async def addon_update(library: AddonLibrary) -> None:
    if not (required_addons := await CloudUtils.get_required_addons()):
        return

    async with Postgres.transaction():
        res = await Postgres.fetchrow(
            """
            SELECT data->'addons' AS addons
            FROM public.bundles WHERE is_production = TRUE
            """
        )
        bundle_update_needed = False
        if res:
            production_addons = dict(res["addons"] or {})
            has_previous_bundle = True
        else:
            production_addons = {}
            has_previous_bundle = False

        for addon_name, addon_version in required_addons:
            if production_addons.get(addon_name) == addon_version:
                continue

            from ayon_server.exceptions import NotFoundException

            try:
                addon = library.addon(addon_name, addon_version)
            except NotFoundException:
                logger.debug(
                    f"Required addon {addon_name} {addon_version} is not installed"
                )
                continue

            logger.debug(
                f"Adding required addon {addon_name} {addon_version} "
                "to production bundle"
            )

            if production_addons.get(addon_name):
                # previous version of the addon is in production, migrate settings

                logger.debug(
                    f"Migrating {addon_name} settings "
                    f"from {production_addons[addon_name]} to {addon_version}"
                )

                try:
                    production_addon = library.addon(
                        addon_name, production_addons[addon_name]
                    )
                    await migrate_addon_settings(
                        source_addon=production_addon,
                        target_addon=addon,
                        source_variant="production",
                        target_variant="production",
                    )
                except Exception as e:
                    log_traceback(f"Error migrating {addon_name} settings")
                    logger.error(f"Unable to migrate {addon_name} settings: {e}")
                    continue

            # add the required addon to production bundle
            bundle_update_needed = True
            production_addons[addon_name] = addon_version

        if bundle_update_needed:
            if has_previous_bundle:
                logger.debug("Updating production bundle with required addons")
                await Postgres.execute(
                    """
                    UPDATE public.bundles
                    SET data = jsonb_set(data, '{addons}', $1::jsonb),
                        updated_at = NOW()
                    WHERE is_production = TRUE
                    """,
                    production_addons,
                )
            else:
                logger.debug("Creating production bundle with required addons")
                await Postgres.execute(
                    """
                    INSERT INTO public.bundles (name, is_production, data)
                    VALUES (
                        concat('InitialBundle_', extract(epoch from now())::int),
                        TRUE,
                        $1
                    )
                    """,
                    {
                        "addons": production_addons,
                        "installer_version": None,
                        "dependency_packages": {},
                    },
                )
            logger.debug("Production bundle updated with required addons")


async def _startup(app: "FastAPI") -> None:
    """Perform the slow part of server startup in the background.

    This runs as a fire-and-forget task kicked off from `lifespan()`, so
    the ASGI app can start accepting connections (and /livez, /ws,
    etc. become reachable) immediately, instead of only after the whole
    chain below - which, with many addons or a slow database, can take
    long enough that k8s liveness probes kill the pod before it boots.
    `app.state.ready` is flipped to True only once everything below,
    including addon endpoints and the frontend, is actually usable.
    """

    await ayon_init()
    await load_access_groups()
    await init_trait_definitions()
    await CloudUtils.clear_cloud_info_cache()

    # Start background tasks

    background_workers.start()
    messaging.start()
    maintenance_scheduler.start()

    # Initialize addons

    start_event = await EventStream.dispatch("server.started", finished=False)

    library = AddonLibrary.getinstance()
    addon_records = list(AddonLibrary.items())
    if library.restart_requested:
        logger.warning("Restart requested, skipping addon setup")
        await EventStream.dispatch(
            "server.restart_requested",
            description="Server restart requested during addon initialization",
        )
        return

    await addon_update(library)

    restart_requested = False
    bad_addons = {}
    for hook in ("pre_setup", "setup"):
        for addon_name, addon in addon_records:
            for version in addon.versions.values():
                if reason := await run_addon_hook(version, hook):
                    bad_addons[(addon_name, version.version)] = reason
                elif (not restart_requested) and version.restart_requested:
                    logger.warning(
                        f"Restart requested during addon {addon_name} {hook}."
                    )
                    restart_requested = True

    for _addon_name, _addon_version in bad_addons:
        reason = bad_addons[(_addon_name, _addon_version)]
        library.unload_addon(_addon_name, _addon_version, reason=reason)

    if restart_requested:
        await EventStream.dispatch(
            "server.restart_requested",
            description="Server restart requested during addon setup",
        )
    else:
        # Initialize endpoints for active addons
        logger.trace("Initializing addon endpoints", nodb=True)
        init_addon_endpoints(app)

        # Addon static dirs must stay exactly here
        logger.trace("Initializing addon static file serving", nodb=True)
        init_addon_static(app)

        # Frontend serves unmatched paths (router default, order does not matter)
        logger.trace("Initializing frontend", nodb=True)
        init_frontend(app)

        await AddonLibrary.clear_addon_list_cache()
        await clear_server_restart_required()

        async def hot_load_addons(_event: "EventModel") -> None:
            await load_new_addon_versions(app)

        # Scan after subscribing: catches versions installed during the startup
        EventStream.subscribe("addon.hot_load", hot_load_addons, all_nodes=True)
        await load_new_addon_versions(app)

        logger.trace(f"{len(app.routes)} routes registered")
        logger.info("Server is now ready to connect")
        app.state.ready = True
        set_ready(True)

        if start_event is not None:
            await EventStream.update(
                start_event,
                status="finished",
                description="Server started",
            )


def _log_startup_task_exception(app: "FastAPI", task: "asyncio.Task[None]") -> None:
    if task.cancelled():
        return
    if (exc := task.exception()) is not None:
        log_exception(exc, message="Unhandled error during server startup")
        app.state.startup_failed = True


@asynccontextmanager
async def lifespan(app: "FastAPI"):
    # Save the process PID
    with open("/var/run/ayon.pid", "w") as f:
        f.write(str(os.getpid()))

    app.state.ready = False
    app.state.startup_failed = False
    set_ready(False)
    startup_task = asyncio.create_task(_startup(app))
    startup_task.add_done_callback(lambda t: _log_startup_task_exception(app, t))

    yield

    logger.info("Server is shutting down")
    app.state.ready = False
    set_ready(False)

    if not startup_task.done():
        startup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await startup_task

    await background_workers.shutdown()
    await messaging.shutdown()
    await Postgres.shutdown()
    logger.info("Server stopped", nodb=True)

import asyncio
import contextlib
import gc
import linecache
import os
import sys
import traceback
import typing
import weakref
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from ayon_server import deprecations
from ayon_server.addons import AddonLibrary, BaseServerAddon
from ayon_server.addons.running import AddonCode, wait_until_stopped
from ayon_server.api.frontend import init_frontend
from ayon_server.api.messaging import messaging
from ayon_server.api.readiness import set_ready
from ayon_server.api.static import addon_static_router
from ayon_server.api.system import (
    clear_server_restart_required,
    require_server_restart,
)
from ayon_server.background.replica_heartbeat import replica_heartbeat
from ayon_server.background.workers import background_workers
from ayon_server.config import ayonconfig
from ayon_server.events import EventStream
from ayon_server.helpers.cloud import CloudUtils
from ayon_server.helpers.modules import _find_addon_namespace, forget_addon_namespace
from ayon_server.helpers.replicas import ServerReplicas
from ayon_server.helpers.server_url import sync_server_url
from ayon_server.initialize import ayon_init
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_exception, log_traceback, logger
from ayon_server.settings.common import _field_adapter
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

    # Addon routers are included while the server runs (from _startup, inside
    # the lifespan, or by a hot load), so FastAPI's merge of their lifespan and
    # startup/shutdown handlers into the app's never runs. It would only keep
    # every router ever included alive after a hot unload, so it is undone.
    lifespan_context = target_app.router.lifespan_context
    on_startup = list(target_app.router.on_startup)
    on_shutdown = list(target_app.router.on_shutdown)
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
    target_app.router.lifespan_context = lifespan_context
    target_app.router.on_startup[:] = on_startup
    target_app.router.on_shutdown[:] = on_shutdown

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
    addon: BaseServerAddon | None = None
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
        if addon is not None:
            await stop_failed_addon_version(target_app, addon)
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


async def confirm_hot_load(event: "EventModel") -> None:
    """Finish the hot load event once every ready replica loaded the addon.

    Each replica checks after its own load, so the last one to load
    finishes it. A replica that dies before loading leaves it pending.
    """
    name, version = event.summary.get("name"), event.summary.get("version")
    if not (name and version):
        return
    await replica_heartbeat.beat()  # publish this replica's addons now
    replicas = [r async for r in ServerReplicas.iter()]
    if (error := ServerReplicas.broken_on(replicas, name, version)) is not None:
        await EventStream.update(
            event.id,
            status="failed",
            description=f"Unable to load addon {name} {version}: {error}",
        )
    elif ServerReplicas.loaded_everywhere(replicas, name, version):
        await EventStream.update(
            event.id,
            status="finished",
            description=f"Addon {name} {version} loaded",
        )


def _route_path(route: Any) -> str:
    """The path of a route, or the prefix of a router added by include_router"""
    if (context := getattr(route, "include_context", None)) is not None:
        return f"{context.prefix}/"  # FastAPI keeps included routers whole
    return getattr(route, "path", "") or ""


def remove_addon_version_endpoints(
    target_app: "FastAPI", addon_name: str, version: str
) -> None:
    """Remove the routes init_addon_version_endpoints added for the version"""
    prefix = f"/api/addons/{addon_name}/{version}/"
    target_app.router.routes[:] = [
        route
        for route in target_app.router.routes
        if not _route_path(route).startswith(prefix)
    ]
    target_app.openapi_schema = None  # rebuilt without them on the next request


def _clear_fastapi_caches() -> None:
    """Drop FastAPI's (and the settings') caches of endpoint functions and models.

    They (and typing's) are bounded, but would keep an unloaded addon
    version's code alive until evicted. Missing ones (other FastAPI
    versions) are skipped.
    """
    from fastapi._compat import v2
    from fastapi.dependencies import models

    for cached in (
        getattr(models, "_is_gen_callable_cached", None),
        getattr(models, "_is_async_gen_callable_cached", None),
        getattr(models, "_is_coroutine_callable_cached", None),
        getattr(v2, "get_cached_model_fields", None),
    ):
        if cache_clear := getattr(cached, "cache_clear", None):
            cache_clear()
    # validators of settings fields, keyed by the settings model classes
    _field_adapter.cache_clear()
    # typing caches the Annotated[Model, ...] aliases FastAPI builds for params
    for cache_clear in getattr(typing, "_cleanups", []):
        cache_clear()


def unsubscribe_addon_hooks(code: AddonCode) -> None:
    """Remove the event handlers that run the addon version's code.

    A handler belongs to the version when it is defined in its modules or
    wraps the addon or its code (bound method, partial, closure, decorator).
    """
    tokens = []
    for hooks in (EventStream.global_hooks, EventStream.local_hooks):
        for mapping in hooks.values():
            for token, handler in mapping.items():
                if code.owns(handler):
                    tokens.append(token)
    for token in tokens:
        EventStream.unsubscribe(token)


TEARDOWN_TIMEOUT = 30  # seconds for the addon's teardown
DRAIN_TIMEOUT = 10  # seconds for its code to stop running after teardown
FREED_CHECK_DELAY = 1.0  # seconds before checking the version left memory
_freed_checks: set[asyncio.Task[None]] = set()


def _check_freed(addon: BaseServerAddon) -> None:
    """Warn if the unloaded version stays in memory (something still holds it)"""
    ref = weakref.ref(addon)
    what = f"{addon.name} {addon.version}"

    async def check() -> None:
        await asyncio.sleep(FREED_CHECK_DELAY)  # callers drop their references
        gc.collect()
        if (obj := ref()) is None:
            return
        holders = sorted({type(r).__name__ for r in gc.get_referrers(obj)} - {"frame"})
        del obj
        logger.warning(
            f"Addon {what} was unloaded but stays in memory, "
            f"held by: {', '.join(holders) or 'unknown'}"
        )

    task = asyncio.create_task(check())
    _freed_checks.add(task)
    task.add_done_callback(_freed_checks.discard)


async def stop_addon_version(target_app: "FastAPI", addon: BaseServerAddon) -> bool:
    """Stop everything the version runs, return False if any of it may still run.

    1. Nothing new reaches it: its routes and event handlers are removed.
    2. Its teardown stops its own work (background tasks, connections).
    3. Everything that still runs its code (requests in progress, tasks,
       threads, callbacks) gets DRAIN_TIMEOUT seconds to finish.
    4. Only then are its modules and FastAPI's caches of it dropped, and it
       may be installed again without a restart.

    A version without teardown, whose teardown failed, or whose code still
    runs stays in AddonLibrary.still_running (reported by the replica) until
    a restart. Its modules are kept, since its code may still run.
    """
    what = f"{addon.name} {addon.version}"
    namespace = _find_addon_namespace(type(addon).__module__)
    code = AddonCode(addon, namespace)
    remove_addon_version_endpoints(target_app, addon.name, addon.version)
    unsubscribe_addon_hooks(code)

    stopped = addon.supports_teardown
    if not stopped:
        logger.warning(f"Addon {what} has no teardown, it runs until a restart")
    else:
        try:
            await asyncio.wait_for(addon.teardown(), TEARDOWN_TIMEOUT)
        except Exception:
            log_traceback(f"Unable to tear down addon {what}")
            stopped = False
    if running := await wait_until_stopped(code, DRAIN_TIMEOUT if stopped else 0):
        logger.warning(f"Addon {what} still runs: {'; '.join(running[:10])}")
        stopped = False
    if not stopped:
        AddonLibrary.getinstance().still_running.add((addon.name, addon.version))
        return False

    if namespace is not None:
        forget_addon_namespace(namespace)
    _clear_fastapi_caches()
    # source lines of its files, kept for tracebacks, and import finders of
    # its directories
    for cache in (linecache.cache, sys.path_importer_cache):
        for path in [p for p in cache if str(p).startswith(code.addon_dir)]:
            cache.pop(path, None)
    # deprecations reported from its files
    for key in [k for k in deprecations._records if k[0].startswith(code.addon_dir)]:
        deprecations._records.pop(key, None)
    # nothing of it is left in memory, so the same version may be installed
    # and loaded again without a restart (installer.activate_addon)
    AddonLibrary.getinstance().known_dirs.discard(addon.addon_dir)
    _check_freed(addon)
    logger.info(f"Addon {what} unloaded")
    return True


async def stop_failed_addon_version(
    target_app: "FastAPI", addon: BaseServerAddon
) -> None:
    """Stop what a version whose setup failed may have started.

    The version is already unloaded as broken. Its teardown runs if it has
    one; anything of it that still runs is reported (still_running).
    """
    what = f"{addon.name} {addon.version}"
    code = AddonCode(addon, _find_addon_namespace(type(addon).__module__))
    remove_addon_version_endpoints(target_app, addon.name, addon.version)
    unsubscribe_addon_hooks(code)
    timeout = 0.0
    if addon.supports_teardown:
        try:
            await asyncio.wait_for(addon.teardown(), TEARDOWN_TIMEOUT)
            timeout = DRAIN_TIMEOUT
        except Exception:
            log_traceback(f"Unable to tear down addon {what}")
    if running := await wait_until_stopped(code, timeout):
        logger.warning(f"Addon {what} failed but still runs: {'; '.join(running)}")
        AddonLibrary.getinstance().still_running.add((addon.name, addon.version))


async def unload_removed_addon_versions(
    target_app: "FastAPI",
) -> list[BaseServerAddon]:
    """Unload the addon versions whose directory was deleted.

    Runs on every addon.hot_unload event and right after a delete on the
    replica that deleted it. The event contents are ignored, so a forged
    event only causes a check of the addons directory. Asks for a restart
    when a version cannot be stopped (no teardown, or it failed).
    Returns the versions removed from the library.
    """
    removed: list[BaseServerAddon] = []
    still_running: list[str] = []
    async with _load_lock:
        handled = 0
        try:
            removed = AddonLibrary.unload_removed_versions()
            for addon in removed:
                if not await stop_addon_version(target_app, addon):
                    still_running.append(f"{addon.name} {addon.version}")
                handled += 1
        except Exception:
            log_traceback("Unable to unload deleted addons live")
            # out of the library but not stopped: they run until a restart
            library = AddonLibrary.getinstance()
            for addon in removed[handled:]:
                library.still_running.add((addon.name, addon.version))
                still_running.append(f"{addon.name} {addon.version}")
            still_running = still_running or ["deleted addons"]
        finally:
            await AddonLibrary.clear_addon_list_cache()
        if still_running:
            await require_server_restart(
                None,
                f"Restart the server to stop {', '.join(still_running)}.",
            )
    return removed


async def confirm_hot_unload(event: "EventModel") -> None:
    """Finish the hot unload event once no ready replica has the addon.

    Each replica checks after its own unload, so the last one finishes it.
    It fails when a replica could not stop the version: it runs there until
    a restart, which the replica asked for.
    """
    name, version = event.summary.get("name"), event.summary.get("version")
    if not name:
        return
    await replica_heartbeat.beat()  # publish this replica's addons now
    replicas = [r async for r in ServerReplicas.iter()]
    what = f"{name} {version}" if version else name
    if hosts := ServerReplicas.still_running_on(replicas, name, version):
        await EventStream.update(
            event.id,
            status="failed",
            description=f"Addon {what} runs until restart on {', '.join(hosts)}",
        )
    elif ServerReplicas.unloaded_everywhere(replicas, name, version):
        await EventStream.update(
            event.id,
            status="finished",
            description=f"Addon {what} unloaded",
        )


def init_addon_static(target_app: "FastAPI") -> None:
    """Serve static files for addon frontends."""

    target_app.include_router(addon_static_router)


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

    restart_requested = False
    bad_addons = {}
    failed: list[BaseServerAddon] = []
    for hook in ("pre_setup", "setup"):
        for addon_name, addon in addon_records:
            for version in addon.versions.values():
                if reason := await run_addon_hook(version, hook):
                    bad_addons[(addon_name, version.version)] = reason
                    failed.append(version)
                elif (not restart_requested) and version.restart_requested:
                    logger.warning(
                        f"Restart requested during addon {addon_name} {hook}."
                    )
                    restart_requested = True

    for _addon_name, _addon_version in bad_addons:
        reason = bad_addons[(_addon_name, _addon_version)]
        library.unload_addon(_addon_name, _addon_version, reason=reason)
    for failed_version in failed:  # what their setup started before failing
        await stop_failed_addon_version(app, failed_version)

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

        async def hot_load_addons(event: "EventModel") -> None:
            await load_new_addon_versions(app)
            await confirm_hot_load(event)

        async def hot_unload_addons(event: "EventModel") -> None:
            await unload_removed_addon_versions(app)
            await confirm_hot_unload(event)

        # Scan after subscribing: catches versions installed during the startup
        EventStream.subscribe("addon.hot_load", hot_load_addons, all_nodes=True)
        EventStream.subscribe("addon.hot_unload", hot_unload_addons, all_nodes=True)
        await load_new_addon_versions(app)
        await unload_removed_addon_versions(app)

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

        # After ready: an unreachable Ynput Cloud must not delay the startup
        try:
            await sync_server_url()
        except Exception:
            log_traceback("Unable to sync the server URL from Ynput Cloud")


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

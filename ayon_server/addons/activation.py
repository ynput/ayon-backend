"""Track bundle changes and notify addons.

Each replica keeps its own snapshot of the variants (production, staging
and names of the dev bundles) each addon version is used in, and calls
`on_bundle_status_change` for the addon versions whose variants changed.
Hooks therefore run on every replica and must be idempotent.
Failed hooks and missed bundle events are handled by the periodic sync
(see ayon_server/background/addon_activation.py).
"""

import asyncio
from typing import TYPE_CHECKING

from ayon_server.addons.library import AddonLibrary
from ayon_server.events import EventStream
from ayon_server.exceptions import NotFoundException
from ayon_server.logging import log_traceback, logger

if TYPE_CHECKING:
    from ayon_server.events.base import EventModel

AddonKey = tuple[str, str]

_lock = asyncio.Lock()

# Variants each addon version was last notified with.
# Addon versions without variants are omitted. None means the state
# is unknown (not notified yet or the hook failed), so the hook is called
# on the next sync regardless of the variants.
_state: dict[AddonKey, list[str] | None] = {}

# Addon versions whose last hook call failed (to log the traceback just once)
_failing: set[AddonKey] = set()

# Hot-loaded addon versions, which are in the library, but not set up yet
initializing: set[AddonKey] = set()


async def _get_addon_variants() -> dict[AddonKey, list[str]]:
    result: dict[AddonKey, list[str]] = {}
    active_versions = await AddonLibrary.getinstance().get_active_versions()
    for name, versions in active_versions.items():
        # Sorted, as the order of the bundles in the database is not stable
        for variant, version in sorted(versions.items()):
            if version:
                result.setdefault((name, version), []).append(variant)
    return result


async def sync_addon_activation(event: "EventModel | None" = None) -> None:
    global _state
    _ = event

    async with _lock:
        current = await _get_addon_variants()
        new_state: dict[AddonKey, list[str] | None] = {}

        def call_order(key: AddonKey) -> tuple[bool, bool, AddonKey]:
            # Versions of an addon may share resources: the version being
            # replaced must clean up before the new one (production last) starts
            variants = current.get(key, [])
            gained = set(variants) - set(_state.get(key) or [])
            return bool(gained), "production" in variants, key

        for key in sorted(set(current) | set(_state), key=call_order):
            addon_name, addon_version = key
            variants = current.get(key, [])
            if _state.get(key, []) == variants:
                if variants:
                    new_state[key] = variants
                continue

            if key in initializing:
                continue  # synced again when loaded

            try:
                addon = AddonLibrary.addon(addon_name, addon_version)
            except NotFoundException:
                continue  # client-only, missing or broken addon

            try:
                await addon.on_bundle_status_change(list(variants))
            except Exception as e:
                msg = f"Error in {addon_name} {addon_version} on_bundle_status_change"
                if key in _failing:
                    logger.debug(f"{msg}: {e}")
                else:
                    log_traceback(msg)
                    _failing.add(key)
                new_state[key] = None  # Retry on the next sync
                continue

            _failing.discard(key)
            if variants:
                new_state[key] = variants

        _state = new_state


async def init_addon_activation() -> None:
    """Notify all addons about their variants and start tracking bundle changes.

    Must be called after all addons are set up.
    """
    global _state

    # Call the hook for every loaded addon version on startup, including
    # those not used in any bundle: the bundles may have changed while
    # the server was down, so these may have something to clean up
    _state = {
        (addon_name, addon_version): None
        for addon_name, definition in AddonLibrary.items()
        for addon_version in definition.versions
    }

    for topic in ("bundle.created", "bundle.updated", "bundle.deleted"):
        EventStream.subscribe(topic, sync_addon_activation, all_nodes=True)
    await sync_addon_activation()

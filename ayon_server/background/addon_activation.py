import asyncio

from ayon_server.addons.activation import sync_addon_activation
from ayon_server.api.readiness import is_ready
from ayon_server.background.background_worker import BackgroundWorker
from ayon_server.logging import log_traceback

SYNC_INTERVAL = 30


class AddonActivation(BackgroundWorker):
    """Periodically sync addon activation on this replica.

    Bundle changes are normally handled right away, using events. This covers
    events missed while disconnected from Redis and retries failed hooks.
    Not a part of the replica heartbeat, which a slow hook would block.
    """

    async def run(self):
        while True:
            await asyncio.sleep(SYNC_INTERVAL)
            if not is_ready():
                continue
            try:
                await sync_addon_activation()
            except Exception:
                log_traceback("Addon activation sync failed")


addon_activation = AddonActivation()

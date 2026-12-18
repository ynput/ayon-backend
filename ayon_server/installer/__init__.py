import asyncio
import os

from ayon_server.addons import AddonLibrary
from ayon_server.api.system import require_server_restart
from ayon_server.background.background_worker import BackgroundWorker
from ayon_server.config import get_addons_dir
from ayon_server.events import EventStream
from ayon_server.installer.addons import install_addon_from_url, unpack_addon
from ayon_server.installer.dependency_packages import download_dependency_package
from ayon_server.installer.installers import download_installer
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_traceback, logger
from ayon_server.utils import create_background_task

from .addons import AddonZipInfo

TOPICS = [
    "addon.install",
    "addon.install_from_url",
    "dependency_package.install_from_url",
    "installer.install_from_url",
]


class TooManyRetries(Exception):
    pass


async def handle_need_restart(installer: "BackgroundInstaller") -> None:
    await asyncio.sleep(1)
    if installer.event_queue.empty() and installer.restart_needed:
        await require_server_restart(
            None, "Restart the server to apply the addon changes."
        )


class BackgroundInstaller(BackgroundWorker):
    def initialize(self) -> None:
        self.event_queue: asyncio.Queue[str] = asyncio.Queue()
        self.restart_needed: bool = False

    async def enqueue(self, event_id: str) -> None:
        logger.debug("Background installer: enqueuing event", event_id=event_id)
        await self.event_queue.put(event_id)

    async def process_event(self, event_id: str, *, no_queue: bool = False) -> None:
        res = await Postgres().fetch(
            " SELECT topic, status, summary, retries FROM events WHERE id = $1 ",
            event_id,
        )

        if not res:
            return

        topic = res[0]["topic"]
        summary = res[0]["summary"]

        if res[0]["status"] == "failed" and res[0]["retries"] > 3:
            logger.error(
                f"Background installer: {topic} failed too many times",
                event_id=event_id,
            )
            raise TooManyRetries()

        logger.info(f"Background installer: processing {topic}", event_id=event_id)

        if topic == "addon.install":
            zip_info = AddonZipInfo(**summary)
            await self.activate_addon(zip_info, await unpack_addon(event_id, zip_info))

        elif topic == "addon.install_from_url":
            await self.activate_addon(
                *await install_addon_from_url(event_id, summary["url"])
            )

        elif topic == "dependency_package.install_from_url":
            await download_dependency_package(event_id, summary["url"])

        elif topic == "installer.install_from_url":
            await download_installer(event_id, summary["url"])

        logger.info(
            f"Background installer: Finished processing {topic}",
            event_id=event_id,
        )

        if no_queue and self.restart_needed:
            await require_server_restart(
                None, "Restart the server to apply the addon changes."
            )
        else:
            create_background_task(handle_need_restart(self))

    async def activate_addon(
        self, zip_info: AddonZipInfo, replaced: bool | None
    ) -> None:
        version_dir = os.path.join(
            get_addons_dir() or "", zip_info.name, zip_info.version
        )
        # Don't create the library here: a fresh scan (e.g. in a CLI process)
        # would already include the version just unpacked
        library = AddonLibrary._instance
        known = library is not None and version_dir in library.known_dirs
        if replaced is False and not known:
            # A new version: every server loads it live (see lifespan.py).
            # A known one failed, or was deleted but could not be stopped,
            # and is still in memory.
            await EventStream.dispatch(
                "addon.hot_load",
                description=f"Loading addon {zip_info.name} {zip_info.version}",
                summary={"name": zip_info.name, "version": zip_info.version},
                finished=False,  # replicas finish it (lifespan.confirm_hot_load)
            )
            return
        # Loaded modules cannot be replaced, and a failed unpack may have
        # removed the previous files: restart
        self.restart_needed = True

    async def run(self) -> None:
        # load past unprocessed events
        res = await Postgres().fetch(
            """
            SELECT id FROM events
            WHERE topic = ANY($1) AND status NOT IN ('finished', 'failed')
            ORDER BY created_at ASC
            """,
            TOPICS,
        )

        for row in res:
            await self.enqueue(row["id"])

        while True:
            event_id = await self.event_queue.get()
            try:
                await self.process_event(event_id)
            except TooManyRetries:
                pass
            except Exception as e:
                log_traceback(
                    "Background installer: error while processing event",
                    event_id=event_id,
                )
                r = await Postgres.fetch(
                    "SELECT retries FROM events WHERE id = $1", event_id
                )
                await EventStream.update(
                    event_id,
                    status="failed",
                    description=f"Failed to process event: {e}",
                    retries=r[0]["retries"] + 1,
                    sender="background-installer",
                    sender_type="system",
                )
                await self.enqueue(event_id)


background_installer = BackgroundInstaller()

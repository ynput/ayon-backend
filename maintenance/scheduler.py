import asyncio
import datetime
from typing import NoReturn

from ayon_server.config import ayonconfig
from ayon_server.logging import log_traceback, logger
from maintenance.maintenance import run_maintenance


class MaintenanceScheduler:
    hour: int = 3  # run at 3:00 every day
    minute: int = 0
    is_running: bool = False
    task: asyncio.Task[None] | None = None

    async def run(self) -> NoReturn:
        while True:
            # Calculate the next scheduled time
            now = datetime.datetime.now()
            next_run = datetime.datetime.combine(
                now.date(), datetime.time(self.hour, self.minute)
            )
            if next_run <= now:
                next_run += datetime.timedelta(days=1)

            # Wait until the next run time
            wait_time = int((next_run - now).total_seconds())
            logger.debug(f"Scheduled maintenance in {wait_time} seconds.")
            await asyncio.sleep(wait_time)

            # Execute the maintenance task
            await run_maintenance()

    def start(self) -> None:
        if not ayonconfig.run_maintenance:
            # maintenance scheduler is disabled
            return

        if self.task:
            # already running
            return
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                logger.info("Maintenance scheduler stopped.")

    async def run_maintenance(self, task_name: str | None = None) -> None:
        if self.is_running:
            logger.warning("Maintenance task is already running.")
            return
        self.is_running = True
        try:
            await run_maintenance(task_name=task_name)
        except Exception:
            log_traceback("Maintenance task failed. This should not happen.")
        self.is_running = False

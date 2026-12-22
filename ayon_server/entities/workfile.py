import os
from typing import NoReturn

from ayon_server.access.utils import ensure_entity_access
from ayon_server.entities.core import ProjectLevelEntity
from ayon_server.entities.models import ModelSet
from ayon_server.entities.models.workfile import (
    WorkfileModel,
    WorkfilePatchModel,
    WorkfilePostModel,
)
from ayon_server.types import ProjectLevelEntityType


class WorkfileEntity(ProjectLevelEntity[WorkfileModel]):
    entity_type: ProjectLevelEntityType = "workfile"
    model = ModelSet(
        "workfile",
        WorkfileModel,
        WorkfilePostModel,
        WorkfilePatchModel,
        dynamic_fields=[],
    )

    async def ensure_create_access(self, user, **kwargs) -> None:
        if user.is_manager or user.is_project_manager(self.project_name):
            return

        await ensure_entity_access(
            user,
            self.project_name,
            "task",
            self.task_id,
            "publish",
        )

    #
    # Properties
    #

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @name.setter
    def name(self, value: str) -> NoReturn:
        raise AttributeError("Cannot set name of a workfile.")

    @property
    def path(self) -> str:
        return self._payload.path

    @path.setter
    def path(self, value: str) -> None:
        self._payload.path = value

    @property
    def task_id(self) -> str:
        return self._payload.task_id

    @task_id.setter
    def task_id(self, value: str) -> None:
        self._payload.task_id = value

    @property
    def parent_id(self) -> str:
        return self.task_id

    @property
    def thumbnail_id(self) -> str | None:
        return self._payload.thumbnail_id

    @thumbnail_id.setter
    def thumbnail_id(self, value: str) -> None:
        self._payload.thumbnail_id = value

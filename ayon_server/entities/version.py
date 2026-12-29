from typing import Any, NoReturn

from ayon_server.access.utils import ensure_entity_access
from ayon_server.entities.core import ProjectLevelEntity
from ayon_server.entities.models import ModelSet
from ayon_server.entities.models.version import (
    VersionModel,
    VersionPatchModel,
    VersionPostModel,
)
from ayon_server.exceptions import (
    ConstraintViolationException,
)
from ayon_server.helpers.hierarchy_cache import invalidate_hierarchy_cache
from ayon_server.lib.postgres import Postgres
from ayon_server.types import ProjectLevelEntityType

BASE_GET_QUERY = """
    SELECT
        entity.id as id,
        entity.version as version,
        entity.product_id as product_id,
        entity.task_id as task_id,
        entity.thumbnail_id as thumbnail_id,
        entity.author as author,
        entity.attrib as attrib,
        entity.data as data,
        entity.active as active,
        entity.status as status,
        entity.tags as tags,
        entity.created_at as created_at,
        entity.updated_at as updated_at,
        entity.created_by as created_by,
        entity.updated_by as updated_by,

        p.name as product_name,
        hierarchy.path as folder_path

    FROM project_{project_name}.versions entity
    JOIN project_{project_name}.products p ON entity.product_id = p.id
    JOIN project_{project_name}.hierarchy hierarchy ON p.folder_id = hierarchy.id
"""


def version_name(version: int) -> str:
    if version < 0:
        return "HERO"
    return f"v{version:03d}"


class VersionEntity(ProjectLevelEntity[VersionModel]):
    entity_type: ProjectLevelEntityType = "version"
    model = ModelSet(
        "version",
        VersionModel,
        VersionPostModel,
        VersionPatchModel,
        dynamic_fields=["path"],
    )
    base_get_query = BASE_GET_QUERY

    @staticmethod
    def preprocess_record(record: dict[str, Any]) -> dict[str, Any]:
        hierarchy_path = record.pop("folder_path", None)
        product_name = record.pop("product_name", None)
        if hierarchy_path and product_name:
            hierarchy_path = hierarchy_path.strip("/")
            vname = version_name(record["version"])
            record["path"] = f"/{hierarchy_path}/{product_name}/{vname}"
        return record

    async def pre_save(self, insert: bool) -> None:
        if await self._changes_folders_with_versions(insert):
            await self._invalidate_folder_list()

        if self.version < 0:
            # Ensure there is no previous hero version
            res = await Postgres.fetchrow(
                f"""
                SELECT id FROM project_{self.project_name}.versions
                WHERE
                    version < 0
                AND id != $1
                AND product_id = $2
                """,
                self.id,
                self.product_id,
            )
            if res is not None:
                raise ConstraintViolationException("Hero version already exists.")

        if self.task_id:
            # Bump the updated_at timestamp of the task
            # in order to re-fetch a new thumbnail
            await Postgres.execute(
                f"""
                UPDATE project_{self.project_name}.tasks
                SET updated_at = NOW()
                WHERE id = $1
                """,
                self.task_id,
            )

    async def delete(self, *args: Any, **kwargs: Any) -> bool:
        async with Postgres.transaction():
            await self._invalidate_folder_list()
            return await super().delete(*args, **kwargs)

    async def _changes_folders_with_versions(self, insert: bool) -> bool:
        """Whether saving this version changes which folders have versions.

        It does when it is the first version in the folder of its product,
        or when it moves to another product.
        """
        if insert:
            res = await Postgres.fetchrow(
                f"""
                SELECT NOT EXISTS (
                    SELECT 1 FROM project_{self.project_name}.products AS p
                    INNER JOIN project_{self.project_name}.versions AS v
                    ON v.product_id = p.id
                    WHERE p.folder_id = (
                        SELECT folder_id FROM project_{self.project_name}.products
                        WHERE id = $1
                    )
                ) AS changes
                """,
                self.product_id,
            )
        else:
            res = await Postgres.fetchrow(
                f"""
                SELECT EXISTS (
                    SELECT 1 FROM project_{self.project_name}.versions
                    WHERE id = $1 AND product_id != $2
                ) AS changes
                """,
                self.id,
                self.product_id,
            )
        return res["changes"]

    async def _invalidate_folder_list(self) -> None:
        """Drop the cached folder list (it shows which folders have versions)."""
        project_name = self.project_name
        await Postgres.on_commit(lambda: invalidate_hierarchy_cache(project_name))

    async def ensure_create_access(self, user, **kwargs) -> None:
        if user.is_manager or user.is_project_manager(self.project_name):
            return

        await ensure_entity_access(
            user,
            self.project_name,
            "product",
            self.product_id,
            "publish",
        )

    async def ensure_update_access(self, user, **kwargs) -> None:
        if user.is_manager or user.is_project_manager(self.project_name):
            return

        await ensure_entity_access(
            user,
            self.project_name,
            "product",
            self.product_id,
            "publish",
        )

    #
    # Properties
    #

    @property
    def name(self) -> str:
        return version_name(self.version)

    @name.setter
    def name(self, value: str) -> NoReturn:
        _ = value
        raise AttributeError("Cannot set name of version.")

    @property
    def version(self) -> int:
        return self._payload.version

    @version.setter
    def version(self, value: int) -> None:
        self._payload.version = value

    @property
    def product_id(self) -> str:
        return self._payload.product_id

    @product_id.setter
    def product_id(self, value: str) -> None:
        self._payload.product_id = value

    @property
    def parent_id(self) -> str:
        return self.product_id

    @property
    def task_id(self) -> str | None:
        return self._payload.task_id

    @task_id.setter
    def task_id(self, value: str | None) -> None:
        self._payload.task_id = value

    @property
    def thumbnail_id(self) -> str | None:
        return self._payload.thumbnail_id

    @thumbnail_id.setter
    def thumbnail_id(self, value: str | None) -> None:
        self._payload.thumbnail_id = value

    @property
    def author(self) -> str | None:
        return self._payload.author

    #
    # Read only properties
    #

    @property
    def path(self) -> str | None:
        return self._payload.path

    def skip_patch_permissions_check(self) -> bool:
        """Checks if current entity is HERO version."""

        return self.payload.version < 0

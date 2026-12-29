from typing import Any

from ayon_server.access.utils import ensure_entity_access
from ayon_server.entities.core import ProjectLevelEntity
from ayon_server.entities.models import ModelSet
from ayon_server.entities.models.product import (
    ProductModel,
    ProductPatchModel,
    ProductPostModel,
)
from ayon_server.helpers.hierarchy_cache import invalidate_hierarchy_cache
from ayon_server.lib.postgres import Postgres
from ayon_server.types import ProjectLevelEntityType

BASE_GET_QUERY = """
    SELECT
        entity.*,
        hierarchy.path as folder_path
    FROM project_{project_name}.products entity
    JOIN project_{project_name}.hierarchy hierarchy
        ON entity.folder_id = hierarchy.id
"""


class ProductEntity(ProjectLevelEntity[ProductModel]):
    entity_type: ProjectLevelEntityType = "product"
    model = ModelSet(
        "product",
        ProductModel,
        ProductPostModel,
        ProductPatchModel,
        dynamic_fields=["path"],
    )
    base_get_query = BASE_GET_QUERY

    @staticmethod
    def preprocess_record(record: dict[str, Any]) -> dict[str, Any]:
        hierarchy_path = record.pop("folder_path", None)
        if hierarchy_path:
            hierarchy_path = hierarchy_path.strip("/")
            record["path"] = f"/{hierarchy_path}/{record['name']}"
        return record

    #
    # Access Control
    #

    async def pre_save(self, insert: bool) -> None:
        """Hook called before saving the entity to the database."""

        if self.product_base_type is None:
            self.product_base_type = self.product_type

        if not insert:
            res = await Postgres.fetchrow(
                f"""
                SELECT EXISTS (
                    SELECT 1 FROM project_{self.project_name}.products
                    WHERE id = $1 AND folder_id != $2
                ) AS moved
                """,
                self.id,
                self.folder_id,
            )
            if res["moved"]:
                # its versions move to another folder
                await self._invalidate_folder_list()

        await Postgres.execute(
            """
            INSERT INTO public.product_types (name)
            VALUES ($1)
            ON CONFLICT DO NOTHING
            """,
            self.product_type,
        )

    async def delete(self, *args: Any, **kwargs: Any) -> bool:
        async with Postgres.transaction():
            # its versions are deleted with it
            await self._invalidate_folder_list()
            return await super().delete(*args, **kwargs)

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
            "folder",
            self.folder_id,
            "publish",
        )

    async def ensure_update_access(self, user, **kwargs) -> None:
        if user.is_manager or user.is_project_manager(self.project_name):
            return

        await ensure_entity_access(
            user,
            self.project_name,
            "folder",
            self.folder_id,
            "publish",
        )

    #
    # Properties
    #

    @property
    def folder_id(self) -> str:
        return self._payload.folder_id

    @folder_id.setter
    def folder_id(self, value: str):
        self._payload.folder_id = value

    @property
    def parent_id(self) -> str:
        return self.folder_id

    @property
    def product_type(self) -> str:
        return self._payload.product_type

    @product_type.setter
    def product_type(self, value: str):
        self._payload.product_type = value

    @property
    def product_base_type(self) -> str | None:
        return self._payload.product_base_type

    @product_base_type.setter
    def product_base_type(self, value: str | None):
        self._payload.product_base_type = value

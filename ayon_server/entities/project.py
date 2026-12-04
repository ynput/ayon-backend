"""ProjectEntity.

along with the project data, this entity also handles
folder_types of the project and the folder hierarchy.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import aiofiles

from ayon_server.entities.core import TopLevelEntity, attribute_library
from ayon_server.entities.models import ModelSet
from ayon_server.entities.models.project import (
    ProjectModel,
    ProjectPatchModel,
    ProjectPostModel,
)
from ayon_server.entities.models.submodels import LinkTypeModel
from ayon_server.entities.project_aux_tables import (
    FolderTypeDict,
    StatusTypeDict,
    TagTypeDict,
    TaskTypeDict,
    aux_table_update,
    link_types_update,
)
from ayon_server.exceptions import NotFoundException, ServiceUnavailableException
from ayon_server.helpers.hierarchy_cache import invalidate_hierarchy_cache
from ayon_server.helpers.inherited_attributes import rebuild_inherited_attributes
from ayon_server.helpers.project_list import PROJECT_SCHEMAS_LOCK, build_project_list
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis
from ayon_server.logging import logger
from ayon_server.utils import (
    RequestCoalescer,
    SQLTool,
    get_nickname,
    json_dumps,
    json_loads,
)

if TYPE_CHECKING:
    from .project_skeleton import ProjectSkeletonEntity


# Fields not stored in the projects table
# (folder types, task types... are stored in the project schema)
NOT_STORED_FIELDS = [
    "folder_types",
    "task_types",
    "link_types",
    "statuses",
    "tags",
    "skeleton",
]


async def clear_project_caches(project_name: str) -> None:
    """Drop the cached project and its anatomy."""
    # project-data first: the anatomy is rebuilt from it
    await Redis.delete("project-data", project_name)
    await Redis.delete("project-anatomy", project_name)


async def ensure_required_project_link_types(
    project_name: str,
    link_types: list[dict[str, Any]],
) -> bool:
    """Ensure that the required link types exist in the project.

    Creates any missing default link types in the database and appends
    them to `link_types` in place, so the caller's already-built payload
    (which holds the same list instance) picks up the new entries too.

    Returns True if any link type was added, so callers that cache
    `link_types` (e.g. as part of a larger payload) know they need to
    refresh that cache.
    """

    from ayon_server.settings.anatomy.link_types import default_link_types

    # identity is the (link_type, input_type, output_type) triple -
    # `name` may differ and color/style ("data") is cosmetic
    existing = {
        (lt["link_type"], lt["input_type"], lt["output_type"]) for lt in link_types
    }
    added = False

    for default_link_type in default_link_types:
        candidate = LinkTypeModel(
            name=default_link_type.name,
            link_type=default_link_type.link_type,
            input_type=default_link_type.input_type,
            output_type=default_link_type.output_type,
            data={"color": default_link_type.color, "style": default_link_type.style},
        )
        identity = (candidate.link_type, candidate.input_type, candidate.output_type)
        if identity in existing:
            continue

        logger.debug(
            f"Creating missing link type {candidate.name} in project {project_name}"
        )

        # `name` isn't guaranteed to match (link_type, input_type, output_type) -
        # e.g. custom link types created via the enum "add new" flow can have an
        # arbitrary name. The table also has a unique index on the
        # (link_type, input_type, output_type) triple, so a conflict can occur
        # on either constraint - omit the conflict target to catch both, then
        # verify what's actually in the database before assuming the insert
        # succeeded or the required link type is genuinely unavailable.
        inserted = await Postgres.fetchrow(
            f"""
            INSERT INTO project_{project_name}.link_types
                (name, link_type, input_type, output_type, data)
            VALUES
                ($1, $2, $3, $4, $5)
            ON CONFLICT DO NOTHING
            RETURNING name, link_type, input_type, output_type, data
            """,
            candidate.name,
            candidate.link_type,
            candidate.input_type,
            candidate.output_type,
            candidate.data,
        )

        if inserted is None:
            # look up by identity only: if the triple exists (under any name),
            # use it. Otherwise the conflict was on `name` alone.
            existing_row = await Postgres.fetchrow(
                f"""
                SELECT name, link_type, input_type, output_type, data
                FROM project_{project_name}.link_types
                WHERE (link_type, input_type, output_type) = ($1, $2, $3)
                """,
                candidate.link_type,
                candidate.input_type,
                candidate.output_type,
            )
            if existing_row is None:
                logger.warning(
                    f"Cannot create required link type {candidate.name} in "
                    f"project {project_name}: the name is used by a different "
                    "link type"
                )
                continue

            # the required triple already exists, just under a different
            # name - reflect the row that's actually in the database
            link_types.append(dict(existing_row))
            added = True
            continue

        link_types.append(candidate.dict())
        added = True

    if added:
        # invalidate the separate anatomy cache (helpers.anatomy.get_project_anatomy)
        # so it doesn't keep serving the stale link types until its own TTL expires
        await Postgres.on_commit(lambda: Redis.delete("project-anatomy", project_name))

    return added


class ProjectEntity(TopLevelEntity[ProjectModel]):
    entity_type: str = "project"
    model = ModelSet(
        "project",
        ProjectModel,
        ProjectPostModel,
        ProjectPatchModel,
        dynamic_fields=["skeleton"],
    )
    # Set per instance by _load(), used by _save() to detect attrib changes
    original_attributes: dict[str, Any] | None = None
    # Set by _save() when folders changed in a way the cached folder list shows
    folder_cache_stale: bool = False

    #
    # Load
    #

    @classmethod
    def return_project_skeleton(
        cls, payload: dict[str, Any]
    ) -> "ProjectSkeletonEntity":
        from ayon_server.helpers.deploy_project import anatomy_to_project_data
        from ayon_server.settings.anatomy import Anatomy

        from .project_skeleton import ProjectSkeletonEntity

        full_payload = dict(payload)

        skeleton_anatomy = full_payload["data"].pop("skeletonAnatomy", None)
        if skeleton_anatomy is None:
            raise NotFoundException("Project skeleton anatomy not found")

        full_payload.update(anatomy_to_project_data(Anatomy(**skeleton_anatomy)))
        full_payload["skeleton"] = True
        if "data" in full_payload:
            full_payload["data"].pop("isSkeleton", None)

        return ProjectSkeletonEntity.from_record(full_payload)

    @classmethod
    async def load(
        cls,
        name: str,
        transaction: Any = None,  # deprecated
        for_update: bool = False,
    ) -> "ProjectEntity":
        """Load a project from the database."""

        if not for_update:
            coalesce = RequestCoalescer()
            return await coalesce(cls._load, name)
        return await cls._load(name, for_update=for_update)

    @classmethod
    async def _load(
        cls,
        name: str,
        for_update: bool = False,
    ) -> "ProjectEntity":
        """Load a project from the database."""

        project_name = name

        if not for_update:
            # if we are not going to update the project, we can use the cache
            # to speed up the loading. Otherwise, we need to lock the project
            # record to prevent concurrent modifications
            if payload := await Redis.get_json("project-data", project_name):
                if isinstance(payload, list):
                    payload = payload[0]

                if payload["data"].get("isSkeleton", False):
                    return cls.return_project_skeleton(payload=payload)

                if await ensure_required_project_link_types(
                    project_name, payload["link_types"]
                ):
                    await Redis.set_json(
                        "project-data", project_name, payload, ttl=3600
                    )

                project = cls.from_record(payload=payload)
                project.original_attributes = payload["attrib"]
                return project

        try:
            project_data = await Postgres.fetchrow(
                f"""
                SELECT *
                FROM public.projects
                WHERE name ILIKE $1
                {"FOR UPDATE NOWAIT" if for_update else ""}
                """,
                name,
            )

            if project_data is None:
                raise NotFoundException(f"Project '{project_name}' not found")

            project_data = dict(project_data)

            if project_data["data"].get("isSkeleton", False):
                await Redis.set_json(
                    "project-data", project_name, project_data, ttl=3600
                )
                return cls.return_project_skeleton(payload=project_data)

            # Load folder types
            folder_types = []
            for name, data in await Postgres.fetch(
                f"""
                SELECT name, data
                FROM project_{project_name}.folder_types
                ORDER BY position
                {"FOR UPDATE" if for_update else ""}
                """
            ):
                folder_types.append({"name": name, **data})

            # Load task types
            task_types = []
            for name, data in await Postgres.fetch(
                f"""
                SELECT name, data
                FROM project_{project_name}.task_types
                ORDER BY position
                {"FOR UPDATE" if for_update else ""}
                """
            ):
                task_types.append({"name": name, **data})

            # Load link types
            link_types = []
            for row in await Postgres.fetch(
                f"""
                SELECT name, link_type, input_type, output_type, data
                FROM project_{project_name}.link_types
                {"FOR UPDATE" if for_update else ""}
                """
            ):
                link_types.append(dict(row))

            # Load statuses
            statuses = []
            for name, data in await Postgres.fetch(
                f"""
                SELECT name, data
                FROM project_{project_name}.statuses
                ORDER BY position
                {"FOR UPDATE" if for_update else ""}
                """
            ):
                statuses.append({"name": name, **data})

            # Load tags
            tags = []
            for name, data in await Postgres.fetch(
                f"""
                SELECT name, data
                FROM project_{project_name}.tags
                ORDER BY position
                {"FOR UPDATE" if for_update else ""}
                """
            ):
                tags.append({"name": name, **data})

            payload = dict(project_data) | {
                "folder_types": folder_types,
                "task_types": task_types,
                "link_types": link_types,
                "statuses": statuses,
                "tags": tags,
            }
        except Postgres.UndefinedTableError:
            # If the project schema does not exist, it means the project was deleted
            raise NotFoundException(f"Project '{project_name}' not found")
        except Postgres.LockNotAvailableError:
            raise ServiceUnavailableException(
                f"Project '{project_name}' is currently being modified"
            )

        await ensure_required_project_link_types(project_name, link_types)

        if for_update:
            # we're inside the caller's transaction, which may still roll back
            # (including the backfill above) - don't publish uncommitted data,
            # just drop the cache and let the next regular load repopulate it.
            # After the commit: dropped earlier, a concurrent load would
            # cache the project as it was before the transaction
            await Postgres.on_commit(lambda: Redis.delete("project-data", project_name))
        else:
            await Redis.set_json("project-data", project_name, payload, ttl=3600)
        project = cls.from_record(payload=payload)
        project.original_attributes = project_data["attrib"]
        return project

    #
    # Save
    #

    @classmethod
    async def refresh_views(cls, **kwargs: Any) -> None:
        await build_project_list()

    async def commit(self):
        """Post-update commit."""
        project_name = self.name

        # The caller may hold a transaction that save() only joined. Caches are
        # dropped after it commits: dropped earlier, a concurrent read would
        # fill them again with the data from before the transaction
        await Postgres.on_commit(lambda: clear_project_caches(project_name))
        if self.folder_cache_stale:
            await Postgres.on_commit(lambda: invalidate_hierarchy_cache(project_name))
            self.folder_cache_stale = False
        # Also after the commit: the project list must not show a project
        # (or its name, label...) from a transaction that is rolled back
        await Postgres.on_commit(self.refresh_views)

    async def save(self, *args, **kwargs) -> bool:
        """Save the project to the database."""
        self.folder_cache_stale = False
        # commit() must not run inside a failed transaction: it would hit
        # InFailedSQLTransactionError and mask the original exception.
        try:
            async with Postgres.transaction():
                result = await self._save()
        except Exception:
            for namespace in ("project-anatomy", "project-data"):
                try:
                    await Redis.delete(namespace, self.name)
                except Exception:
                    pass
            raise
        await self.commit()
        self.original_attributes = json_loads(
            json_dumps(self.attrib.dict(exclude_none=True))
        )
        return result

    async def _save(self) -> bool:
        assert self.folder_types, "Project must have at least one folder type"
        assert self.task_types, "Project must have at least one task type"
        assert self.statuses, "Project must have at least one status"

        self.config.pop("productTypes", None)  # legacy

        project_name = self.name
        if self.exists:
            fields = self.fields_to_save([*NOT_STORED_FIELDS, "created_at", "name"])
            fields["updated_at"] = datetime.now()

            await Postgres.execute(
                *SQLTool.update(
                    "public.projects", f"WHERE name='{project_name}'", **fields
                )
            )

            # Compare in JSON form, as loaded from the DB (dates are strings there)
            if self.original_attributes != json_loads(json_dumps(fields["attrib"])):
                await rebuild_inherited_attributes(self.name, fields["attrib"])
                self.folder_cache_stale = True

        else:
            # Create a project record. The project stores the attribute
            # defaults as its own values (changing a default later
            # does not affect existing projects)
            fields = self.fields_to_save(NOT_STORED_FIELDS)
            fields["attrib"] = {
                **attribute_library.project_defaults,
                **fields["attrib"],
            }
            await Postgres.execute(*SQLTool.insert("projects", **fields))
            # Create a new schema for the project tablespace
            await Postgres.execute(f"CREATE SCHEMA project_{project_name}")

            # Create tables in the newly created schema
            await Postgres.execute(f"SET LOCAL search_path TO project_{project_name}")

            async with aiofiles.open("schemas/schema.project.sql") as f:
                schema_sql = await f.read()
            await Postgres.execute(schema_sql)

        #
        # Save aux tables
        #
        if await aux_table_update(project_name, "folder_types", self.folder_types):
            self.folder_cache_stale = True
        await aux_table_update(project_name, "task_types", self.task_types)
        if await aux_table_update(project_name, "statuses", self.statuses):
            self.folder_cache_stale = True
        await aux_table_update(project_name, "tags", self.tags)
        await link_types_update(project_name, "link_types", self.link_types)
        return True

    #
    # Delete
    #

    async def delete(self, *args, **kwargs) -> bool:
        """Delete existing project."""
        if not self.name:
            raise KeyError("Unable to delete project. Not loaded")

        project_name = self.name
        try:
            async with Postgres.transaction():
                await Postgres.advisory_xact_lock(PROJECT_SCHEMAS_LOCK)
                if not self.skeleton:
                    await Postgres.execute(
                        f"DROP SCHEMA project_{project_name} CASCADE"
                    )
                await Postgres.execute(
                    "DELETE FROM public.projects WHERE name = $1", project_name
                )
        finally:
            # After the commit: dropped inside the transaction, a concurrent
            # read would cache the deleted project again. Dropped when the
            # delete failed too (the next read then loads the project again)
            await Postgres.on_commit(lambda: clear_project_caches(project_name))
        # after commit: a rebuild during the transaction still saw the project
        await Postgres.on_commit(lambda: invalidate_hierarchy_cache(project_name))
        await Postgres.on_commit(build_project_list)
        return True

    def as_user(self, user):
        payload = self._payload.model_copy()
        if user.is_guest:
            payload.data = {}
            payload.config = {}
        return payload

    #
    # Properties
    #

    @property
    def nickname(self) -> str:
        """Return the project nickname."""
        return get_nickname(str(self.created_at) + self.name, 2)

    @property
    def code(self) -> str:
        """Get the project code."""
        return self._payload.code

    @code.setter
    def code(self, value: str) -> None:
        """Set the project code."""
        self._payload.code = value

    @property
    def label(self) -> str | None:
        """Get the project label."""
        return self._payload.label

    @label.setter
    def label(self, value: str | None) -> None:
        """Set the project label."""
        self._payload.label = value

    @property
    def library(self) -> bool:
        """Return True if the entity is a library."""
        return self._payload.library

    @library.setter
    def library(self, value: bool) -> None:
        """Set the entity type to library."""
        self._payload.library = value

    @property
    def config(self) -> dict[str, Any]:
        """Return the entity configuration."""
        return self._payload.config

    @config.setter
    def config(self, value: dict[str, Any]) -> None:
        """Set the entity configuration."""
        self._payload.config = value

    # Project aux tables

    @property
    def folder_types(self) -> Sequence[FolderTypeDict]:
        """Return the folder types."""
        return self._payload.folder_types

    @folder_types.setter
    def folder_types(self, value: Sequence[FolderTypeDict]) -> None:
        """Set the folder types."""
        self._payload.folder_types = list(value)

    @property
    def task_types(self) -> Sequence[TaskTypeDict]:
        """Return the task types."""
        return self._payload.task_types

    @task_types.setter
    def task_types(self, value: Sequence[TaskTypeDict]) -> None:
        """Set the task types."""
        self._payload.task_types = list(value)

    @property
    def statuses(self) -> Sequence[StatusTypeDict]:
        """Return the statuses."""
        return self._payload.statuses

    @statuses.setter
    def statuses(self, value: Sequence[StatusTypeDict]) -> None:
        """Set the statuses."""
        self._payload.statuses = list(value)

    @property
    def tags(self) -> Sequence[TagTypeDict]:
        """Return the tags."""
        return self._payload.tags

    @tags.setter
    def tags(self, value: Sequence[TagTypeDict]) -> None:
        """Set the tags."""
        self._payload.tags = list(value)

    # Link types. Black sheep of aux tables

    @property
    def link_types(self) -> Sequence[LinkTypeModel]:
        """Return the link types."""
        return self._payload.link_types

    @link_types.setter
    def link_types(self, value: list[LinkTypeModel]) -> None:
        """Set the link types."""
        self._payload.link_types = value

    @property
    def skeleton(self) -> bool:
        """Return True if the project is a skeleton."""
        return False

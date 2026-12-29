import asyncio
from typing import TYPE_CHECKING, Any

from ayon_server.access.permissions import (
    AttributeReadAccessList,
    AttributeWriteAccessList,
    EndpointsAccessList,
    FolderAccess,
    FolderAccessList,
    Permissions,
)
from ayon_server.helpers.project_list import (
    PROJECT_SCHEMAS_LOCK,
    get_project_list,
    project_schema_exists,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from ayon_server.types import normalize_to_dict

if TYPE_CHECKING:
    from ayon_server.events import EventModel


class AccessGroups:
    access_groups: dict[tuple[str, str], Permissions] = {}
    _update_lock = asyncio.Lock()

    @classmethod
    async def load(cls) -> None:
        groups: dict[tuple[str, str], Permissions] = {}
        async with cls._update_lock, Postgres.transaction():
            await Postgres.advisory_xact_lock(PROJECT_SCHEMAS_LOCK, shared=True)
            async for row in Postgres.iterate(
                "SELECT name, data FROM public.access_groups"
            ):
                groups[(row["name"], "_")] = Permissions.from_record(row["data"])

            project_list = await get_project_list(force_load=True)
            for project in project_list:
                project_name = project.name
                async for row in Postgres.iterate(
                    f"SELECT name, data FROM project_{project_name}.access_groups"
                ):
                    groups[(row["name"], project_name)] = Permissions.from_record(
                        row["data"]
                    )
            cls.access_groups = groups

    @classmethod
    async def update_hook(cls, event: "EventModel") -> None:
        if event.topic not in (
            "access_group.deleted",
            "access_group.updated",
            "entity.project.renamed",
            "entity.project_skeleton.renamed",
        ):
            return
        async with cls._update_lock, Postgres.transaction():
            await Postgres.advisory_xact_lock(PROJECT_SCHEMAS_LOCK, shared=True)
            groups = cls.access_groups.copy()
            if event.topic.startswith("entity."):
                projects = {event.payload["oldValue"], event.payload["newValue"]}
                for project in projects:
                    groups = {
                        key: value for key, value in groups.items() if key[1] != project
                    }
                    if not await project_schema_exists(project):
                        continue
                    async for row in Postgres.iterate(
                        f"SELECT name, data FROM project_{project}.access_groups"
                    ):
                        groups[(row["name"], project)] = Permissions.from_record(
                            row["data"]
                        )
                cls.access_groups = groups
                return

            name = event.summary["name"]
            projects = {event.project or "_"}
            if event.topic == "access_group.deleted" and not event.project:
                projects.update(project for group, project in groups if group == name)
            for project in projects:
                key = (name, project)
                if project != "_" and not await project_schema_exists(project):
                    groups.pop(key, None)
                    continue
                schema = "public" if project == "_" else f"project_{project}"
                res = await Postgres.fetchrow(
                    f"SELECT data FROM {schema}.access_groups WHERE name = $1", name
                )
                if res:
                    groups[key] = Permissions.from_record(res["data"])
                else:
                    groups.pop(key, None)
            cls.access_groups = groups
            logger.debug(f"Refreshed access group {name}")

    @classmethod
    def add_access_group(
        cls, name: str, project_name: str, permissions: Permissions
    ) -> None:
        cls.access_groups[(name, project_name)] = permissions

    @classmethod
    def combine(
        cls, access_group_names: list[str], project_name: str = "_"
    ) -> Permissions:
        """Create aggregated permissions object for a given list of access_groups.

        If a project name is specified and there is a project-level override
        for a given access group, it will be used.
        Ohterwise a "_" (default) access group will be used.
        """

        result: dict[str, Any] | None = None

        for access_group_name in access_group_names:
            if (access_group_name, project_name) in cls.access_groups:
                access_group = cls.access_groups[(access_group_name, project_name)]
            elif (access_group_name, "_") in cls.access_groups:
                access_group = cls.access_groups[(access_group_name, "_")]
            else:
                continue

            if result is None:
                result = access_group.model_dump()
                continue

            for perm_name, value in access_group:
                if hasattr(value, "enabled"):
                    if not value.enabled:
                        result[perm_name] = {"enabled": False}
                        continue
                    elif not result[perm_name]["enabled"]:
                        continue

                if perm_name in ["project", "studio", "advanced"]:
                    for k, v in result.get(perm_name, {}).items():
                        old_value = result[perm_name].get(k, 0)
                        new_value = value.__getattribute__(k)
                        if isinstance(v, bool | int):
                            result[perm_name][k] = max(old_value, new_value)

                elif perm_name in ("create", "read", "update", "delete"):
                    # TODO: deduplicate
                    assert isinstance(value, FolderAccessList)
                    result[perm_name]["access_list"] = list(
                        {
                            FolderAccess(**normalize_to_dict(r))
                            for r in result[perm_name].get("access_list", [])
                        }
                        | set(value.access_list)
                    )

                elif perm_name in ("attrib_read", "attrib_write"):
                    assert isinstance(
                        value, AttributeReadAccessList | AttributeWriteAccessList
                    )
                    result[perm_name]["attributes"] = list(
                        set(result[perm_name].get("attributes", []))
                        | set(value.attributes)
                    )

                    if isinstance(value, AttributeWriteAccessList):
                        result[perm_name]["fields"] = list(
                            set(result[perm_name].get("fields", [])) | set(value.fields)
                        )

                elif perm_name == "endpoints":
                    assert isinstance(value, EndpointsAccessList)
                    result[perm_name]["endpoints"] = list(
                        set(result[perm_name].get("endpoints", []))
                        | set(value.endpoints)
                    )

        if not result:
            return Permissions()
        return Permissions(**result)

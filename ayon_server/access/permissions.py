from typing import Any

import aiocache
from pydantic import ValidationInfo, field_validator

from ayon_server.enum import EnumRegistry
from ayon_server.enum.enum_item import EnumItem
from ayon_server.lib.postgres import Postgres
from ayon_server.settings import BaseSettingsModel, SettingsField
from ayon_server.utils import json_dumps


def _folder_access_type_enum():
    return [
        {"value": "assigned", "label": "Assigned"},
        {"value": "hierarchy", "label": "Hierarchy"},
        {"value": "children", "label": "Children"},
    ]


def _top_level_fields_enum() -> list[dict[str, str]]:
    return [
        {"value": "name", "label": "Change entity name"},
        {"value": "label", "label": "Change entity label"},
        {"value": "status", "label": "Change entity status"},
        {"value": "tags", "label": "Change entity tags"},
        {"value": "active", "label": "Enable or disable entity"},
        {"value": "parent_id", "label": "Move folder"},
        {"value": "folder_type", "label": "Change folder type"},
        {"value": "folder_id", "label": "Move task"},
        {"value": "task_type", "label": "Change task type"},
        {"value": "assignees", "label": "Change task assignees"},
        {"value": "product_base_type", "label": "Change product base type"},
        {"value": "product_type", "label": "Change product type"},
        {"value": "data", "label": "Change additional data"},
    ]


def _activities_permissions_enum() -> list[dict[str, str]]:
    return [
        {"value": "comment", "label": "Comment"},
        {"value": "reviewable", "label": "Upload reviewables"},
    ]


@aiocache.cached(ttl=300)
async def _attr_enum():
    return [
        {"value": row["name"], "label": row["title"] or row["name"]}
        async for row in Postgres.iterate(
            """
            SELECT name, data->'title' as title FROM public.attributes
            ORDER BY COALESCE(data->>'title', name)
            """
        )
    ]


@aiocache.cached(ttl=300)
async def _actions_enum() -> list[EnumItem]:
    return await EnumRegistry.resolve("actions")


async def _link_types_enum(project_name: str | None = None) -> list[EnumItem]:
    return await EnumRegistry.resolve(
        "linkTypes",
        project_name=project_name,
    )


class FolderAccess(BaseSettingsModel):
    """FolderAccess model defines a single whitelist item on accessing a folder."""

    _layout = "compact"

    access_type: str = SettingsField(
        "assigned",
        title="Type",
        enum_resolver=_folder_access_type_enum,
    )

    path: str | None = SettingsField(
        "",
        title="Path",
        description="The path of the folder to allow access to. "
        "Required for access_type 'hierarchy and 'children'",
        example="/assets/characters",
        widget="hierarchy",
    )

    def __hash__(self):
        return hash(json_dumps(self.model_dump()))

    @field_validator("path")
    @classmethod
    def validate_path(cls, value, info: ValidationInfo):
        # Do not store path if the access_type does not support it
        if info.data["access_type"] not in ["hierarchy", "children"]:
            return None
        # We display path WITH a leading slash
        # access control filters remove it when conditions are evaluated
        # but in the access list we want to have it
        value = "/" + value.strip("/")
        return value


class BasePermissionsModel(BaseSettingsModel):
    _isGroup = True
    enabled: bool = SettingsField(False)


class FolderAccessList(BasePermissionsModel):
    access_list: list[FolderAccess] = SettingsField(
        default_factory=list, layout="compact"
    )


class AttributeReadAccessList(BasePermissionsModel):
    # We cannot restrict reading top-level fields for now
    # as they are not nullable and we need to return at least something
    # Keeping this here for the future reference
    # fields: list[str] = SettingsField(
    #     title="Readable fields",
    #     default_factory=list,
    #     enum_resolver=top_level_fields_enum,
    # )

    attributes: list[str] = SettingsField(
        title="Readable attributes",
        default_factory=list,
        enum_resolver=_attr_enum,
    )


class AttributeWriteAccessList(BasePermissionsModel):
    attributes: list[str] = SettingsField(
        title="Writable attributes",
        default_factory=list,
        enum_resolver=_attr_enum,
    )
    fields: list[str] = SettingsField(
        title=" ",
        default_factory=list,
        enum_resolver=_top_level_fields_enum,
        widget="switchbox",
    )


class EndpointsAccessList(BasePermissionsModel):
    endpoints: list[str] = SettingsField(default_factory=list)


class ActionsAccessList(BasePermissionsModel):
    actions: list[str] = SettingsField(
        default_factory=list,
        enum_resolver=_actions_enum,
    )


class ActivitiesAccessList(BasePermissionsModel):
    activities: list[str] = SettingsField(
        title=" ",
        default_factory=list,
        enum_resolver=_activities_permissions_enum,
        widget="switchbox",
    )


class EntityLinksAccessList(BasePermissionsModel):
    link_types: list[str] = SettingsField(
        default_factory=list,
        enum_resolver=_link_types_enum,
    )


# Model for studio management permissions


class StudioManagementPermissions(BaseSettingsModel):
    create_projects: bool = SettingsField(
        False,
        title="Create projects",
        description="Allow users to create new projects",
        scope=["studio"],
        widget="permission",
    )

    list_all_users: bool = SettingsField(
        False,
        title="List all users",
        description="Allow users to list all users in the studio",
        scope=["studio"],
        widget="permission",
    )

    # For future use, if needed

    # list_all_projects: bool = SettingsField(
    #     False,
    #     title="List all projects",
    #     scope=["studio"],
    #     widget="permission",
    # )


# Model for Project management permissions


class ProjectManagementPermissions(BaseSettingsModel):
    manage: bool = SettingsField(
        False,
        title="Project management",
        description=(
            "Grant manager rights within this project, including anatomy and addon "
            "settings, but not project access administration or studio management"
        ),
    )
    anatomy: int = SettingsField(
        0,
        title="Project anatomy",
        description="Allow users to view or edit the project anatomy",
        widget="permission",
    )
    access: int = SettingsField(
        0,
        title="Project access",
        description="Allow users to view or assign users to project access groups",
        widget="permission",
    )
    settings: int = SettingsField(
        0,
        title="Project addon settings",
        description="Allow users to view or edit the project addon settings",
        widget="permission",
    )
    force_delete: bool = SettingsField(
        False,
        title="Allow force delete folders",
        description=(
            "Allow users to delete folders that contain products, "
            "together with all their products and versions"
        ),
    )


# Full permissions model, we separate project and studio permissions here
# To be able to return just the relevant part of the permissions to the client
# But the model used to store all the permissions is the combined one


class ProjectAdvancedPermissions(BaseSettingsModel):
    show_sibling_tasks: bool = SettingsField(
        True,
        title="Show sibling tasks",
        description=(
            "If a user can access a task through the 'Assigned' permission, "
            "enabling this will also show all sibling tasks in the same folder. "
            "When disabled, only the assigned task is visible."
        ),
    )


class Permissions(BaseSettingsModel):
    _layout = "root"

    studio: StudioManagementPermissions = SettingsField(
        default_factory=StudioManagementPermissions,
        title="Studio permissions",
        scope=["studio"],
    )

    project: ProjectManagementPermissions = SettingsField(
        default_factory=ProjectManagementPermissions,
        title="Project permissions",
    )

    create: FolderAccessList = SettingsField(
        default_factory=FolderAccessList,
        title="Restrict folder creation",
        description="Whitelist folders a user can create",
    )

    read: FolderAccessList = SettingsField(
        default_factory=FolderAccessList,
        title="Restrict folder read",
        description="Whitelist folders a user can read",
    )

    update: FolderAccessList = SettingsField(
        default_factory=FolderAccessList,
        title="Restrict folder update",
        description="Whitelist folders a user can update",
    )

    publish: FolderAccessList = SettingsField(
        default_factory=FolderAccessList,
        title="Restrict publishing",
        description="Whitelist folders a user can publish to",
    )

    delete: FolderAccessList = SettingsField(
        default_factory=FolderAccessList,
        title="Restrict folder delete",
        description="Whitelist folders a user can delete",
    )

    attrib_read: AttributeReadAccessList = SettingsField(
        default_factory=AttributeReadAccessList,
        title="Restrict attribute read",
        description="Whitelist attributes a user can read",
    )

    attrib_write: AttributeWriteAccessList = SettingsField(
        default_factory=AttributeWriteAccessList,
        title="Restrict attribute update",
        description="Whitelist attributes a user can write",
    )

    activities: ActivitiesAccessList = SettingsField(
        default_factory=ActivitiesAccessList,
        title="Restrict activities",
        description="Whitelist activities a user can perform",
    )

    actions: ActionsAccessList = SettingsField(
        default_factory=ActionsAccessList,
        title="Restrict actions",
        description="Whitelist actions a user can perform",
    )

    links: EntityLinksAccessList = SettingsField(
        default_factory=EntityLinksAccessList,
        title="Restrict entity links creation",
        description="Whitelist link types a user can create between entities",
    )

    endpoints: EndpointsAccessList = SettingsField(
        default_factory=EndpointsAccessList,
        title="Restrict REST endpoints",
        description="Whitelist REST endpoints a user can access",
    )

    advanced: ProjectAdvancedPermissions = SettingsField(
        default_factory=lambda: ProjectAdvancedPermissions(),
        title="Advanced access control",
    )

    @classmethod
    def from_record(cls, perm_dict: dict[str, Any]) -> "Permissions":
        """Recreate a permission object from a JSON object."""
        return cls(**perm_dict)

from typing import Any
from unittest.mock import AsyncMock

import pytest

from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.access.task_access import ensure_task_read_access
from ayon_server.access.utils import (
    AccessChecker,
    ensure_entity_access,
    folder_access_list,
)
from ayon_server.entities import FolderEntity, TaskEntity, UserEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.helpers.get_entity_class import get_entity_class
from ayon_server.lib.postgres import Postgres
from ayon_server.types import AccessType, ProjectLevelEntityType

FOLDER_ID = "123456781234123412341234567890ab"
ENTITY_PAYLOADS = {
    "folder": {"name": "child", "parent_id": FOLDER_ID},
    "task": {"name": "animation", "task_type": "Animation", "folder_id": FOLDER_ID},
    "product": {
        "name": "renderMain",
        "product_type": "render",
        "folder_id": FOLDER_ID,
    },
    "version": {"version": 1, "product_id": FOLDER_ID},
    "representation": {"name": "exr", "version_id": FOLDER_ID},
    "workfile": {"path": "work/scene.ma", "task_id": FOLDER_ID},
}


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    restricted = {
        access_type: {"enabled": True, "access_list": []}
        for access_type in ("read", "create", "update", "delete", "publish")
    }
    restricted["advanced"] = {"show_sibling_tasks": False}
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("lead", "_"): Permissions.from_record(restricted),
            ("lead", "project_a"): Permissions.from_record(
                {**restricted, "project": {"manage": True}}
            ),
        },
    )
    return UserEntity(
        {
            "name": "lead",
            "data": {"accessGroups": {"project_a": ["lead"], "project_b": ["lead"]}},
        },
        exists=True,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "access_type", ["read", "create", "update", "delete", "publish"]
)
async def test_folder_access_is_unrestricted_only_in_managed_project(
    scoped_manager: UserEntity, access_type: AccessType
) -> None:
    assert await folder_access_list(scoped_manager, "project_a", access_type) is None

    with pytest.raises(ForbiddenException):
        await folder_access_list(scoped_manager, "project_b", access_type)


@pytest.mark.anyio
async def test_manager_bypasses_cached_folder_restrictions(
    scoped_manager: UserEntity,
) -> None:
    scoped_manager.path_access_cache = {"project_a": {"read": []}}

    assert await folder_access_list(scoped_manager, "project_a") is None


@pytest.mark.anyio
async def test_access_checker_used_by_folder_listing(
    scoped_manager: UserEntity,
) -> None:
    checker = AccessChecker()
    await checker.load(scoped_manager, "project_a")

    assert checker.is_none
    assert checker["restricted/child"]

    with pytest.raises(ForbiddenException):
        await AccessChecker().load(scoped_manager, "project_b")


@pytest.mark.anyio
@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
async def test_root_folder_creation(
    scoped_manager: UserEntity, project_name: str
) -> None:
    folder = FolderEntity(project_name, {"name": "new_folder"})

    if project_name == "project_a":
        await ensure_entity_access(
            scoped_manager, project_name, "folder", None, "create"
        )
        await folder.ensure_create_access(scoped_manager)
    else:
        with pytest.raises(ForbiddenException):
            await ensure_entity_access(
                scoped_manager, project_name, "folder", None, "create"
            )
        with pytest.raises(ForbiddenException):
            await folder.ensure_create_access(scoped_manager)


@pytest.mark.anyio
async def test_nested_folder_creation(
    scoped_manager: UserEntity, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetchrow = AsyncMock(return_value={"path": "restricted"})
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)

    for project_name in ("project_a", "project_b"):
        folder = FolderEntity(project_name, {"name": "child", "parent_id": FOLDER_ID})
        if project_name == "project_a":
            await folder.ensure_create_access(scoped_manager)
            fetchrow.assert_not_awaited()
        else:
            with pytest.raises(ForbiddenException):
                await folder.ensure_create_access(scoped_manager)


@pytest.mark.anyio
@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
async def test_task_creation_and_reading_unassigned_siblings(
    scoped_manager: UserEntity, project_name: str
) -> None:
    task = TaskEntity(
        project_name,
        {
            "name": "animation",
            "task_type": "Animation",
            "folder_id": FOLDER_ID,
            "assignees": ["another_user"],
        },
    )

    if project_name == "project_a":
        await task.ensure_create_access(scoped_manager)
        await task.ensure_read_access(scoped_manager)
        await ensure_task_read_access(
            scoped_manager, project_name, FOLDER_ID, ["another_user"]
        )
    else:
        with pytest.raises(ForbiddenException):
            await task.ensure_create_access(scoped_manager)
        with pytest.raises(ForbiddenException):
            await task.ensure_read_access(scoped_manager)
        with pytest.raises(ForbiddenException):
            await ensure_task_read_access(
                scoped_manager, project_name, FOLDER_ID, ["another_user"]
            )


@pytest.mark.anyio
async def test_scoped_folder_access_requires_membership(
    scoped_manager: UserEntity,
) -> None:
    with pytest.raises(ForbiddenException, match="No access group assigned"):
        await folder_access_list(scoped_manager, "unassigned")


@pytest.mark.anyio
async def test_guest_does_not_bypass_folder_or_task_restrictions(
    scoped_manager: UserEntity,
) -> None:
    scoped_manager.data["isGuest"] = True

    with pytest.raises(ForbiddenException):
        await folder_access_list(scoped_manager, "project_a")
    with pytest.raises(ForbiddenException):
        await ensure_entity_access(
            scoped_manager, "project_a", "folder", None, "create"
        )
    with pytest.raises(ForbiddenException):
        await FolderEntity("project_a", {"name": "root"}).ensure_create_access(
            scoped_manager
        )
    with pytest.raises(ForbiddenException):
        await ensure_task_read_access(scoped_manager, "project_a", FOLDER_ID, [])


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
async def test_global_manager_folder_and_task_access_is_unchanged(role: str) -> None:
    user = UserEntity({"name": "manager", "data": {role: True}}, exists=True)

    assert await folder_access_list(user, "unassigned") is None
    assert await ensure_entity_access(user, "unassigned", "folder", None, "create")
    await FolderEntity("unassigned", {"name": "root"}).ensure_create_access(user)
    await ensure_task_read_access(user, "unassigned", FOLDER_ID, [])


@pytest.mark.anyio
async def test_regular_user_keeps_explicit_folder_and_assigned_task_access(
    scoped_manager: UserEntity, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        AccessGroups.access_groups,
        ("lead", "project_b"),
        Permissions.from_record(
            {
                "read": {
                    "enabled": True,
                    "access_list": [
                        {"access_type": "hierarchy", "path": "/allowed"},
                        {"access_type": "assigned"},
                    ],
                },
                "advanced": {"show_sibling_tasks": False},
            }
        ),
    )
    monkeypatch.setattr(
        "ayon_server.access.utils.get_assigned_task_folder_paths",
        AsyncMock(return_value={"paths": []}),
    )
    fetchrow = AsyncMock(return_value=None)
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)

    checker = AccessChecker()
    await checker.load(scoped_manager, "project_b")

    assert not checker.is_none
    assert checker["allowed/child"]
    assert not checker["restricted/child"]
    await ensure_task_read_access(
        scoped_manager, "project_b", FOLDER_ID, [scoped_manager.name]
    )
    with pytest.raises(ForbiddenException):
        await ensure_task_read_access(
            scoped_manager, "project_b", FOLDER_ID, ["another_user"]
        )


@pytest.mark.anyio
@pytest.mark.parametrize("entity_type", ENTITY_PAYLOADS)
@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize(
    "scope", ["managed", "restricted", "unassigned", "guest", "global"]
)
async def test_entity_create_update_scope(
    scoped_manager: UserEntity,
    monkeypatch: pytest.MonkeyPatch,
    entity_type: ProjectLevelEntityType,
    action: str,
    scope: str,
) -> None:
    project_name = {
        "managed": "project_a",
        "restricted": "project_b",
        "unassigned": "unassigned",
        "guest": "project_a",
        "global": "unassigned",
    }[scope]
    scoped_manager.data["isGuest"] = scope == "guest"
    scoped_manager.data["isManager"] = scope == "global"
    fetchrow = AsyncMock(return_value={"path": "restricted"})
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)
    entity = get_entity_class(entity_type)(project_name, ENTITY_PAYLOADS[entity_type])
    check = getattr(entity, f"ensure_{action}_access")

    if scope in ("managed", "global"):
        await check(scoped_manager)
        fetchrow.assert_not_awaited()
    else:
        with pytest.raises(ForbiddenException):
            await check(scoped_manager)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "entity_type,action,access_type",
    [
        ("folder", "create", "create"),
        ("folder", "update", "update"),
        ("task", "create", "create"),
        ("task", "update", "update"),
        ("product", "create", "publish"),
        ("product", "update", "publish"),
        ("version", "create", "publish"),
        ("version", "update", "publish"),
        ("representation", "create", "publish"),
        ("representation", "update", "publish"),
        ("workfile", "create", "publish"),
        ("workfile", "update", "update"),
    ],
)
async def test_entity_retains_ordinary_create_update_permissions(
    scoped_manager: UserEntity,
    monkeypatch: pytest.MonkeyPatch,
    entity_type: ProjectLevelEntityType,
    action: str,
    access_type: AccessType,
) -> None:
    permissions = AccessGroups.access_groups[("lead", "_")].model_dump()
    permissions[access_type] = {"enabled": False}
    monkeypatch.setitem(
        AccessGroups.access_groups,
        ("lead", "project_b"),
        Permissions.from_record(permissions),
    )
    entity = get_entity_class(entity_type)("project_b", ENTITY_PAYLOADS[entity_type])

    await getattr(entity, f"ensure_{action}_access")(scoped_manager)


@pytest.mark.anyio
@pytest.mark.parametrize("manage", [False, True])
async def test_folder_thumbnail_keeps_publish_permission_fallback(
    scoped_manager: UserEntity, monkeypatch: pytest.MonkeyPatch, manage: bool
) -> None:
    permissions: dict[str, Any] = AccessGroups.access_groups[("lead", "_")].model_dump()
    permissions["publish"] = {"enabled": False}
    permissions["project"]["manage"] = manage
    monkeypatch.setitem(
        AccessGroups.access_groups,
        ("lead", "project_b"),
        Permissions.from_record(permissions),
    )
    folder = FolderEntity("project_b", {"name": "shot"})

    await folder.ensure_update_access(scoped_manager, thumbnail_only=True)
    if not manage:
        with pytest.raises(ForbiddenException):
            await folder.ensure_update_access(scoped_manager)

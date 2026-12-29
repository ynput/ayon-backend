import pytest

from api.users.permissions import (
    build_user_permissions_model,
    get_my_project_permissions,
    get_user_project_permissions,
)
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions, ProjectManagementPermissions
from ayon_server.entities import UserEntity
from ayon_server.exceptions import ForbiddenException


def test_project_management_defaults_off() -> None:
    assert ProjectManagementPermissions().manage is False
    assert Permissions.from_record({"project": {"anatomy": 2}}).project.manage is False


@pytest.mark.parametrize("manage", [False, True])
def test_project_management_serialization(manage: bool) -> None:
    permissions = Permissions(project=ProjectManagementPermissions(manage=manage))

    restored = Permissions.model_validate_json(permissions.model_dump_json())

    assert restored.project.manage is manage


@pytest.mark.parametrize(
    "grants",
    [(False, False), (False, True), (True, False), (True, True)],
)
def test_project_management_combines_groups(
    monkeypatch: pytest.MonkeyPatch, grants: tuple[bool, bool]
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            (name, "_"): Permissions(
                project=ProjectManagementPermissions(manage=manage)
            )
            for name, manage in zip(("first", "second"), grants, strict=True)
        },
    )

    combined = AccessGroups.combine(["first", "second"], "project_a")

    assert combined.project.manage is any(grants)


@pytest.mark.parametrize("global_grant, project_grant", [(True, False), (False, True)])
@pytest.mark.parametrize("project_name", ["project_a", "Quantum_Demo"])
def test_project_management_override_replaces_global_group(
    monkeypatch: pytest.MonkeyPatch,
    global_grant: bool,
    project_grant: bool,
    project_name: str,
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("artist", "_"): Permissions(
                project=ProjectManagementPermissions(manage=global_grant)
            ),
            ("artist", project_name): Permissions(
                project=ProjectManagementPermissions(manage=project_grant)
            ),
        },
    )

    assert (
        AccessGroups.combine(["artist"], project_name).project.manage is project_grant
    )
    assert AccessGroups.combine(["artist"], "project_b").project.manage is global_grant
    user = UserEntity(
        {
            "name": "artist",
            "data": {
                "accessGroups": {project_name: ["artist"], "project_b": ["artist"]}
            },
        },
        exists=True,
    )
    assert user.is_project_manager(project_name) is project_grant
    assert user.is_project_manager("project_b") is global_grant


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
async def test_global_manager_project_permissions(role: str) -> None:
    user = UserEntity({"name": "manager", "data": {role: True}}, exists=True)

    permissions = await get_my_project_permissions("project_a", user)

    assert permissions.project.manage is True
    assert permissions.project.anatomy == 2
    assert permissions.project.access == 2
    assert permissions.project.settings == 2
    assert permissions.project.force_delete is True


@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
def test_global_manager_manages_any_project(role: str) -> None:
    user = UserEntity({"name": "manager", "data": {role: True}}, exists=True)

    assert user.is_project_manager("project_a") is True
    assert user.is_project_manager("project_b") is True


@pytest.mark.parametrize("project_name", ["project_a", "Quantum_Demo"])
def test_project_manager_is_scoped(
    monkeypatch: pytest.MonkeyPatch, project_name: str
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("artist", "_"): Permissions(),
            ("artist", project_name): Permissions(
                project=ProjectManagementPermissions(manage=True)
            ),
        },
    )
    user = UserEntity(
        {
            "name": "artist",
            "data": {
                "accessGroups": {
                    project_name.upper(): ["artist"],
                    "project_b": ["artist"],
                }
            },
        },
        exists=True,
    )

    assert user.is_project_manager(project_name) is True
    assert user.is_project_manager("project_b") is False
    assert user.is_manager is False


def test_project_manager_requires_membership(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {("lead", "_"): Permissions(project=ProjectManagementPermissions(manage=True))},
    )
    user = UserEntity(
        {"name": "artist", "data": {"defaultAccessGroups": ["lead"]}},
        exists=True,
    )

    with pytest.raises(ForbiddenException, match="No access group assigned"):
        user.is_project_manager("project_a")


@pytest.mark.parametrize("project_name", ["", "_"])
@pytest.mark.parametrize("is_manager", [False, True])
def test_project_manager_rejects_studio_scope(
    project_name: str, is_manager: bool
) -> None:
    user = UserEntity(
        {"name": "artist", "data": {"isManager": is_manager}}, exists=True
    )

    assert user.is_project_manager(project_name) is False


@pytest.mark.parametrize("is_manager", [False, True])
def test_guest_is_not_project_manager(
    monkeypatch: pytest.MonkeyPatch, is_manager: bool
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {("lead", "_"): Permissions(project=ProjectManagementPermissions(manage=True))},
    )
    user = UserEntity(
        {
            "name": "guest",
            "data": {
                "isGuest": True,
                "isManager": is_manager,
                "accessGroups": {"project_a": ["lead"]},
            },
        },
        exists=True,
    )

    assert user.is_project_manager("project_a") is False


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("lead", "_"): Permissions(
                project=ProjectManagementPermissions(manage=True)
            ),
            ("lead", "project_b"): Permissions(),
        },
    )
    return UserEntity(
        {
            "name": "lead",
            "data": {
                "defaultAccessGroups": ["lead"],
                "accessGroups": {
                    "project_a": ["lead"],
                    "project_b": ["lead"],
                    "_": ["lead"],
                    "": ["lead"],
                },
            },
        },
        exists=True,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("guest", [False, True])
async def test_project_permission_responses_include_effective_management_rights(
    scoped_manager: UserEntity, monkeypatch: pytest.MonkeyPatch, guest: bool
) -> None:
    scoped_manager.data["isGuest"] = guest
    global_manager = UserEntity(
        {"name": "manager", "data": {"isManager": True}}, exists=True
    )

    async def load_user(user_name: str) -> UserEntity:
        assert user_name == scoped_manager.name
        return scoped_manager

    monkeypatch.setattr(UserEntity, "load", load_user)
    all_permissions = build_user_permissions_model(scoped_manager)
    assert all_permissions.projects is not None
    for project_name in ("project_a", "project_b", "_", ""):
        individual = await get_my_project_permissions(project_name, scoped_manager)
        other_user = await get_user_project_permissions(
            project_name, scoped_manager.name, global_manager
        )
        project = individual.project
        implied = project_name == "project_a" and not guest
        assert project.anatomy == (2 if implied else 0)
        assert project.settings == (2 if implied else 0)
        assert project.force_delete is implied
        assert project.access == 0
        assert all_permissions.projects[project_name] == individual == other_user
        assert scoped_manager.permissions(project_name).project.anatomy == 0
        assert scoped_manager.permissions(project_name).project.settings == 0
        assert scoped_manager.permissions(project_name).project.force_delete is False


@pytest.mark.anyio
@pytest.mark.parametrize("manage", [False, True])
async def test_explicit_project_permissions_are_preserved(
    monkeypatch: pytest.MonkeyPatch, manage: bool
) -> None:
    configured = Permissions.from_record(
        {
            "project": {
                "manage": manage,
                "anatomy": 1,
                "access": 2,
                "settings": 1,
                "force_delete": True,
            },
            "read": {"enabled": True, "access_list": []},
        }
    )
    monkeypatch.setattr(AccessGroups, "access_groups", {("artist", "_"): configured})
    user = UserEntity(
        {"name": "artist", "data": {"accessGroups": {"project_a": ["artist"]}}},
        exists=True,
    )

    result = await get_my_project_permissions("project_a", user)
    assert result.project.anatomy == (2 if manage else 1)
    assert result.project.settings == (2 if manage else 1)
    assert result.project.access == 2
    assert result.project.force_delete is True
    assert result.read == configured.read
    assert configured.project.anatomy == configured.project.settings == 1


@pytest.mark.parametrize("key", ["project.anatomy", "project.settings"])
@pytest.mark.parametrize("write", [False, True])
def test_project_manager_has_named_permissions_only_in_managed_project(
    scoped_manager: UserEntity, key: str, write: bool
) -> None:
    scoped_manager.check_permissions(key, "project_a", write=write)

    with pytest.raises(ForbiddenException):
        scoped_manager.check_permissions(key, "project_b", write=write)

    assert scoped_manager.permissions("project_a").project.anatomy == 0
    assert scoped_manager.permissions("project_a").project.settings == 0
    assert scoped_manager.is_manager is False


@pytest.mark.parametrize("key", ["project.anatomy", "project.settings"])
@pytest.mark.parametrize("project_name", [None, "", "_"])
@pytest.mark.parametrize("write", [False, True])
def test_project_management_does_not_imply_projectless_permissions(
    scoped_manager: UserEntity, key: str, project_name: str | None, write: bool
) -> None:
    with pytest.raises(ForbiddenException):
        scoped_manager.check_permissions(key, project_name, write=write)


@pytest.mark.parametrize("key", ["project.anatomy", "project.settings"])
def test_named_project_management_permissions_require_membership(
    scoped_manager: UserEntity, key: str
) -> None:
    with pytest.raises(ForbiddenException, match="No access group assigned"):
        scoped_manager.check_permissions(key, "unassigned", write=True)


@pytest.mark.parametrize("key", ["project.anatomy", "project.settings"])
@pytest.mark.parametrize("write", [False, True])
def test_guest_does_not_inherit_named_project_management_permissions(
    scoped_manager: UserEntity, key: str, write: bool
) -> None:
    scoped_manager.data["isGuest"] = True

    with pytest.raises(ForbiddenException):
        scoped_manager.check_permissions(key, "project_a", write=write)


@pytest.mark.parametrize(
    "key", ["project.access", "project.force_delete", "studio.settings"]
)
@pytest.mark.parametrize("project_name", [None, "project_a", "project_b"])
@pytest.mark.parametrize("write", [False, True])
def test_project_management_does_not_imply_independent_permissions(
    scoped_manager: UserEntity, key: str, project_name: str | None, write: bool
) -> None:
    with pytest.raises(ForbiddenException):
        scoped_manager.check_permissions(key, project_name, write=write)


@pytest.mark.parametrize("permission", ["anatomy", "settings", "access"])
@pytest.mark.parametrize("level", [0, 1, 2])
@pytest.mark.parametrize("write", [False, True])
def test_explicit_project_permissions_keep_existing_access_levels(
    monkeypatch: pytest.MonkeyPatch, permission: str, level: int, write: bool
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {("artist", "_"): Permissions.from_record({"project": {permission: level}})},
    )
    user = UserEntity(
        {"name": "artist", "data": {"accessGroups": {"project_a": ["artist"]}}},
        exists=True,
    )
    key = f"project.{permission}"

    if level >= (2 if write else 1):
        user.check_permissions(key, "project_a", write=write)
    else:
        with pytest.raises(ForbiddenException):
            user.check_permissions(key, "project_a", write=write)


@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
@pytest.mark.parametrize(
    "key", ["project.anatomy", "project.settings", "project.access", "studio.settings"]
)
@pytest.mark.parametrize("project_name", [None, "_", "project_a"])
def test_global_manager_named_permissions_are_unchanged(
    role: str, key: str, project_name: str | None
) -> None:
    user = UserEntity({"name": "manager", "data": {role: True}}, exists=True)

    user.check_permissions(key, project_name, write=True)

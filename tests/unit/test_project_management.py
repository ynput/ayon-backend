import pytest

from api.users.permissions import get_my_project_permissions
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
def test_project_management_override_replaces_global_group(
    monkeypatch: pytest.MonkeyPatch, global_grant: bool, project_grant: bool
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("artist", "_"): Permissions(
                project=ProjectManagementPermissions(manage=global_grant)
            ),
            ("artist", "project_a"): Permissions(
                project=ProjectManagementPermissions(manage=project_grant)
            ),
        },
    )

    assert AccessGroups.combine(["artist"], "project_a").project.manage is project_grant
    assert AccessGroups.combine(["artist"], "project_b").project.manage is global_grant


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


def test_project_manager_is_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("artist", "_"): Permissions(),
            ("artist", "project_a"): Permissions(
                project=ProjectManagementPermissions(manage=True)
            ),
        },
    )
    user = UserEntity(
        {
            "name": "artist",
            "data": {
                "accessGroups": {"Project_A": ["artist"], "project_b": ["artist"]}
            },
        },
        exists=True,
    )

    assert user.is_project_manager("project_a") is True
    assert user.is_project_manager("PROJECT_A") is True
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

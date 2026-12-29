from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.access.utils import folder_access_list
from ayon_server.activities.activity_categories import ActivityCategories
from ayon_server.entities import FolderEntity, UserEntity
from ayon_server.entity_search.search import get_access_limits
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.graphql.resolvers import kanban, products, tasks, versions
from ayon_server.graphql.utils import process_attrib_data
from ayon_server.lib.postgres import Postgres

pytestmark = pytest.mark.anyio


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    restricted = {
        "read": {
            "enabled": True,
            "access_list": [
                {"access_type": "hierarchy", "path": "/allowed"},
                {"access_type": "assigned"},
            ],
        },
        "advanced": {"show_sibling_tasks": False},
        "attrib_read": {"enabled": True, "attributes": ["fps"]},
    }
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


async def test_search_limits_are_project_scoped(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity
) -> None:
    monkeypatch.setattr(
        "ayon_server.access.utils.get_assigned_task_folder_paths",
        AsyncMock(return_value={"paths": []}),
    )
    categories = AsyncMock(return_value=["Public"])
    monkeypatch.setattr(ActivityCategories, "get_accessible_categories", categories)

    assert await get_access_limits(scoped_manager, "project_a") == {}
    categories.assert_not_awaited()
    limits = await get_access_limits(scoped_manager, "project_b")
    assert set(limits["folder_access"]) == {"allowed", "allowed/%"}
    assert limits["task_access"] == (["allowed", "allowed/%"], "lead")
    assert limits["readable_attributes"] == ["fps"]
    assert limits["comment_categories"] == ["Public"]
    # A previous lookup in another project must not leak its restrictions.
    assert await get_access_limits(scoped_manager, "project_a") == {}


@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
async def test_global_search_limits_unchanged(role: str) -> None:
    user = UserEntity({"name": "manager", "data": {role: True}}, exists=True)

    assert await get_access_limits(user, "unassigned") == {}
    assert await get_access_limits(None, "unassigned") == {}


async def test_search_rejects_guests_and_unassigned_users(
    scoped_manager: UserEntity,
) -> None:
    with pytest.raises(ForbiddenException, match="No access group assigned"):
        await get_access_limits(scoped_manager, "unassigned")
    scoped_manager.data["isGuest"] = True
    with pytest.raises(ForbiddenException, match="Guests"):
        await get_access_limits(scoped_manager, "project_a")


@pytest.mark.parametrize("module", [tasks, products, versions])
@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
async def test_graphql_query_acl_scope(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    module,
    project_name: str,
) -> None:
    project = SimpleNamespace(statuses=[], task_types=[], folder_types=[])
    monkeypatch.setattr(module.ProjectEntity, "load", AsyncMock(return_value=project))
    fields = MagicMock(
        any_endswith=lambda *args: False,
        find_field=lambda *args: None,
    )
    monkeypatch.setattr(module, "FieldInfo", Mock(return_value=fields))
    folder_acl = AsyncMock(return_value=['"allowed"', '"allowed/%"'])
    monkeypatch.setattr(module, "create_folder_access_list", folder_acl)
    resolve = AsyncMock()
    monkeypatch.setattr(module, "resolve", resolve)
    info = SimpleNamespace(context={"user": scoped_manager})
    root = SimpleNamespace(project_name=project_name)
    resolver = getattr(module, f"get_{module.__name__.rsplit('.', 1)[-1]}")

    await resolver(root, info)

    query = resolve.call_args.args[3]
    assert ("path like ANY" in query) is (project_name == "project_b")
    if module is tasks and project_name == "project_b":
        assert "tasks.assignees::text[]" in query
    if project_name == "project_a":
        folder_acl.assert_not_awaited()


@pytest.mark.parametrize("assignees", [None, ["artist"]])
async def test_kanban_project_management_bypasses_read_restrictions(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    assignees: list[str] | None,
) -> None:
    monkeypatch.setattr(
        Postgres,
        "fetch",
        AsyncMock(
            return_value=[
                {"name": "project_a", "code": "A"},
                {"name": "project_b", "code": "B"},
            ]
        ),
    )
    monkeypatch.setattr(
        kanban,
        "get_accessible_users",
        AsyncMock(return_value={"project_a": {"lead"}, "project_b": {"lead"}}),
    )
    resolve = AsyncMock()
    monkeypatch.setattr(kanban, "resolve", resolve)
    info = SimpleNamespace(context={"user": scoped_manager})

    await kanban.get_kanban.__wrapped__(
        None, info, projects=["project_a", "project_b"], assignees_any=assignees
    )

    query = resolve.call_args.args[3]
    managed, restricted = query.split(" UNION ALL ")
    assert "project_project_a.tasks" in managed
    assert ("t.assignees &&" in managed) is bool(assignees)
    if assignees:
        assert "artist" in managed
    assert "project_project_b.tasks" in restricted
    assert "t.assignees && '{lead}'" in restricted


async def test_kanban_validates_assignees_for_project_manager(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity
) -> None:
    monkeypatch.setattr(
        Postgres, "fetch", AsyncMock(return_value=[{"name": "project_a", "code": "A"}])
    )
    info = SimpleNamespace(context={"user": scoped_manager})

    with pytest.raises(BadRequestException):
        await kanban.get_kanban.__wrapped__(
            None, info, projects=["project_a"], assignees_any=["invalid'username"]
        )


async def test_multiple_groups_and_overrides_apply_after_grant_and_revoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restricted = {
        "read": {"enabled": True, "access_list": []},
        "attrib_read": {"enabled": True, "attributes": []},
        "attrib_write": {"enabled": True, "attributes": [], "fields": []},
    }

    def permissions(manage: bool) -> Permissions:
        return Permissions.from_record({**restricted, "project": {"manage": manage}})

    groups = {
        ("first", "_"): permissions(True),
        ("second", "_"): permissions(False),
        ("first", "project_b"): permissions(False),
    }
    monkeypatch.setattr(AccessGroups, "access_groups", groups)

    # Mask an inherited grant, grant through another group, then revoke the last grant.
    for first, second, allowed in (
        (True, False, True),
        (False, False, False),
        (False, True, True),
        (False, False, False),
    ):
        groups[("first", "project_a")] = permissions(first)
        groups[("second", "project_a")] = permissions(second)
        user = UserEntity(
            {
                "name": "lead",
                "data": {
                    "accessGroups": {
                        "project_a": ["first", "second"],
                        "project_b": ["first", "second"],
                    }
                },
            },
            exists=True,
        )
        for project_name in ("project_a", "project_b"):
            has_management = allowed and project_name == "project_a"
            assert user.is_project_manager(project_name) is has_management
            folder = FolderEntity(
                project_name, {"name": "shot", "attrib": {"description": "Private"}}
            )
            assert ("description" in folder.as_user(user).attrib) is has_management
            assert process_attrib_data(
                {"description": "Private"}, user=user, project_name=project_name
            ) == ({"description": "Private"} if has_management else {})
            if has_management:
                user.check_permissions("project.anatomy", project_name, write=True)
                assert await folder_access_list(user, project_name) is None
                assert await get_access_limits(user, project_name) == {}
                folder.patch(
                    folder.model.patch_model(attrib={"description": "Updated"}),
                    user=user,
                )
                assert folder.attrib.description == "Updated"
            else:
                with pytest.raises(ForbiddenException):
                    user.check_permissions("project.anatomy", project_name, write=True)
                with pytest.raises(ForbiddenException):
                    await folder_access_list(user, project_name)
                with pytest.raises(ForbiddenException):
                    await get_access_limits(user, project_name)
                with pytest.raises(ForbiddenException):
                    folder.patch(
                        folder.model.patch_model(attrib={"description": "Updated"}),
                        user=user,
                    )
            with pytest.raises(ForbiddenException):
                user.check_permissions("project.access", project_name, write=True)
            with pytest.raises(ForbiddenException):
                user.check_permissions("studio.create_projects", project_name)
        assert not user.is_manager

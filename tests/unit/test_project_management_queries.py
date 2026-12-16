from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.activities.activity_categories import ActivityCategories
from ayon_server.entities import UserEntity
from ayon_server.entity_search.search import get_access_limits
from ayon_server.exceptions import ForbiddenException
from ayon_server.graphql.resolvers import products, tasks, versions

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

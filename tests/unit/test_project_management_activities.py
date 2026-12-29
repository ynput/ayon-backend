import importlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, Request

from api.activities import activity
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.activities.models import ProjectActivityPostModel
from ayon_server.entities import FolderEntity, UserEntity
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.graphql.resolvers import activities
from ayon_server.lib.postgres import Postgres

imports = importlib.import_module("api.data_import.import_data")
creation = importlib.import_module("ayon_server.activities.create_activity")
pytestmark = pytest.mark.anyio


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    restricted = {
        "create": {"enabled": True, "access_list": []},
        "attrib_write": {"enabled": True, "attributes": [], "fields": []},
        "activities": {"enabled": True, "activities": []},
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


@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
async def test_activity_type_creation_scope(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity, project_name: str
) -> None:
    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(Postgres, "transaction", transaction)
    execute = AsyncMock()
    monkeypatch.setattr(Postgres, "execute", execute)
    monkeypatch.setattr(
        Postgres,
        "prepare",
        AsyncMock(return_value=SimpleNamespace(executemany=AsyncMock())),
    )
    for name, result in (
        ("get_parents_from_entity", []),
        ("extract_mentions", set()),
        ("get_watcher_list", []),
        ("get_references_from_entity", set()),
    ):
        monkeypatch.setattr(creation, name, AsyncMock(return_value=result))
    monkeypatch.setattr(creation.entity_indexer, "enqueue", AsyncMock())
    folder = FolderEntity(project_name, {"name": "shot"})
    if project_name == "project_a":
        result = await creation.create_activity(
            folder, "comment", "Hello", user=scoped_manager, create_events=False
        )
        assert len(result) == 32
        execute.assert_awaited_once()
    else:
        with pytest.raises(ForbiddenException, match="create comment"):
            await creation.create_activity(
                folder, "comment", "Hello", user=scoped_manager, create_events=False
            )
        execute.assert_not_awaited()


@pytest.mark.parametrize("scope", ["managed", "other", "guest", "global"])
async def test_comment_category_write_scope(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity, scope: str
) -> None:
    project_name = "project_b" if scope == "other" else "project_a"
    scoped_manager.data["isGuest"] = scope == "guest"
    scoped_manager.data["isManager"] = scope == "global"
    monkeypatch.setattr(
        activity.ProjectEntity, "load", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        activity.ActivityCategories,
        "get_accessible_categories",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        activity, "get_guest_activity_category", AsyncMock(return_value="Private")
    )
    monkeypatch.setattr(
        FolderEntity,
        "load",
        AsyncMock(return_value=FolderEntity(project_name, {"name": "shot"})),
    )
    monkeypatch.setattr(
        activity.EntityAccessHelper, "ensure_entity_access", AsyncMock()
    )
    create = AsyncMock(return_value="a" * 32)
    monkeypatch.setattr(activity, "create_activity", create)
    monkeypatch.setattr(activity, "ensure_watching", AsyncMock())
    payload = ProjectActivityPostModel(
        activity_type="comment", body="Hello", data={"category": "Private"}
    )
    if scope in ("managed", "global"):
        result = await activity.post_project_activity(
            project_name, "folder", "b" * 32, scoped_manager, payload, BackgroundTasks()
        )
        assert result.id == "a" * 32
        create.assert_awaited_once()
    else:
        with pytest.raises(ForbiddenException, match="activity category"):
            await activity.post_project_activity(
                project_name,
                "folder",
                "b" * 32,
                scoped_manager,
                payload,
                BackgroundTasks(),
            )
        create.assert_not_awaited()


@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
async def test_activity_read_categories(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity, project_name: str
) -> None:
    monkeypatch.setattr(
        activities.ProjectEntity, "load", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        activities.ActivityCategories,
        "get_activity_categories",
        AsyncMock(return_value=[]),
    )
    accessible = AsyncMock(return_value=["Public"])
    monkeypatch.setattr(
        activities.ActivityCategories, "get_accessible_categories", accessible
    )
    monkeypatch.setattr(
        activities, "create_folder_access_list", AsyncMock(return_value=None)
    )
    resolve = AsyncMock(return_value=activities.ActivitiesConnection())
    monkeypatch.setattr(activities, "resolve", resolve)
    await activities.get_activities(
        SimpleNamespace(project_name=project_name),
        SimpleNamespace(context={"user": scoped_manager}),
    )
    query = resolve.call_args.args[3]
    assert ("activity_data->>'category' = ANY" in query) is (
        project_name == "project_b"
    )
    assert accessible.await_count == (0 if project_name == "project_a" else 1)


@pytest.mark.parametrize(
    "scope",
    ["managed", "other", "unassigned", "projectless", "global", "guest", "ordinary"],
)
async def test_import_admission(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity, scope: str
) -> None:
    project_name = {
        "managed": "project_a",
        "other": "project_b",
        "unassigned": "missing",
        "projectless": None,
        "global": "project_b",
        "guest": "project_a",
        "ordinary": "project_b",
    }[scope]
    scoped_manager.data["isManager"] = scope == "global"
    scoped_manager.data["isGuest"] = scope == "guest"
    if scope == "ordinary":
        monkeypatch.setitem(
            AccessGroups.access_groups, ("lead", "project_b"), Permissions()
        )
    monkeypatch.setattr(
        imports, "normalize_project_name", AsyncMock(side_effect=lambda p: p)
    )
    get = AsyncMock(return_value=None)
    monkeypatch.setattr(imports.Redis, "get", get)
    expected_error = (
        BadRequestException
        if scope in ("managed", "global", "ordinary")
        else ForbiddenException
    )
    with pytest.raises(expected_error):
        await imports.import_data(
            Request({"type": "http"}),
            "folder",
            scoped_manager,
            "missing-file",
            [],
            project_name=project_name,
        )
    assert get.await_count == (1 if scope in ("managed", "global", "ordinary") else 0)


@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
async def test_imported_comment_categories(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity, project_name: str
) -> None:
    monkeypatch.setattr(
        imports.ActivityCategories,
        "get_activity_categories",
        AsyncMock(return_value=[{"name": "Private"}]),
    )
    monkeypatch.setattr(imports.ProjectEntity, "load", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        imports.ActivityCategories,
        "get_accessible_categories",
        AsyncMock(return_value=[]),
    )
    checker = imports._CommentChecker(project_name, scoped_manager)
    if project_name == "project_a":
        assert await checker.check("Hello", "private") == "Private"
    else:
        with pytest.raises(ForbiddenException):
            await checker.check("Hello", "private")
    with pytest.raises(BadRequestException, match="Unknown comment category"):
        await checker.check("Hello", "missing")


async def test_scoped_manager_cannot_import_accounts(
    scoped_manager: UserEntity,
) -> None:
    with pytest.raises(ForbiddenException, match="admin"):
        await imports.import_data(
            Request({"type": "http"}),
            "user",
            scoped_manager,
            "file",
            [],
            project_name="project_a",
        )

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from api.entity_lists import entity_list_folders
from api.links import links
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.entities import FolderEntity, UserEntity
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.graphql.resolvers.links import get_links
from ayon_server.graphql.resolvers.project_links import get_project_links
from ayon_server.lib.postgres import Postgres

INPUT_ID = "a" * 32
OUTPUT_ID = "b" * 32
LINK_TYPE = "reference|folder|folder"
pytestmark = pytest.mark.anyio


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    restricted = {
        "links": {"enabled": True, "link_types": []},
        "read": {
            "enabled": True,
            "access_list": [{"access_type": "hierarchy", "path": "/allowed"}],
        },
        "update": {"enabled": True, "access_list": []},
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


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch):
    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(Postgres, "transaction", transaction)
    monkeypatch.setattr(Postgres, "set_project_schema", AsyncMock())
    execute = AsyncMock()
    monkeypatch.setattr(Postgres, "execute", execute)
    monkeypatch.setattr(
        Postgres,
        "fetchrow",
        AsyncMock(
            return_value={
                "owner": "another_user",
                "label": "Lists",
                "parent_id": None,
                "access": {},
                "data": {},
            }
        ),
    )
    return execute


@pytest.mark.parametrize(
    "action", ["create_link", "delete_link", "update_folder", "delete_folder"]
)
@pytest.mark.parametrize(
    "scope",
    ["managed", "other", "guest", "unassigned", "isManager", "isAdmin", "isService"],
)
async def test_link_and_list_folder_management_scope(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    database: AsyncMock,
    action: str,
    scope: str,
) -> None:
    project_name = (
        "project_b"
        if scope == "other"
        else "missing"
        if scope == "unassigned"
        else "project_a"
    )
    scoped_manager.data["isGuest"] = scope == "guest"
    for role in ("isManager", "isAdmin", "isService"):
        scoped_manager.data[role] = scope == role
    folder = FolderEntity(project_name, {"name": "shot"})
    load = AsyncMock(return_value=folder)
    monkeypatch.setattr(FolderEntity, "load", load)

    async def invoke():
        if action == "create_link":
            return links._validate_link(
                links.CreateLinkRequestModel(
                    input=INPUT_ID, output=OUTPUT_ID, link_type=LINK_TYPE
                ),
                scoped_manager,
                project_name,
            )
        if action == "delete_link":
            return await links._ensure_delete_access(
                scoped_manager, project_name, "folder", "folder", INPUT_ID, OUTPUT_ID
            )
        if action == "update_folder":
            return await entity_list_folders.update_entity_list_folder(
                scoped_manager,
                project_name,
                INPUT_ID,
                entity_list_folders.EntityListFolderPatchModel(label="Updated"),
            )
        return await entity_list_folders.delete_entity_list_folder(
            scoped_manager, project_name, INPUT_ID
        )

    if scope in ("managed", "isManager", "isAdmin", "isService"):
        await invoke()
        if action.endswith("_folder"):
            database.assert_awaited_once()
        if action == "delete_link":
            load.assert_not_awaited()
    else:
        with pytest.raises(ForbiddenException):
            await invoke()
        database.assert_not_awaited()


@pytest.mark.parametrize("action", ["update", "delete"])
async def test_list_folder_ownership_still_allows_ordinary_user(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    database: AsyncMock,
    action: str,
) -> None:
    row = await Postgres.fetchrow("")
    row["owner"] = scoped_manager.name
    if action == "update":
        await entity_list_folders.update_entity_list_folder(
            scoped_manager,
            "project_b",
            INPUT_ID,
            entity_list_folders.EntityListFolderPatchModel(label="Updated"),
        )
    else:
        await entity_list_folders.delete_entity_list_folder(
            scoped_manager, "project_b", INPUT_ID
        )
    database.assert_awaited_once()


async def test_ordinary_link_permissions_remain_supported(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity
) -> None:
    monkeypatch.setitem(
        AccessGroups.access_groups,
        ("lead", "project_b"),
        Permissions.from_record(
            {
                "links": {"enabled": True, "link_types": [LINK_TYPE]},
                "update": {"enabled": True, "access_list": []},
            }
        ),
    )
    parsed = links._validate_link(
        links.CreateLinkRequestModel(
            input=INPUT_ID, output=OUTPUT_ID, link_type=LINK_TYPE
        ),
        scoped_manager,
        "project_b",
    )
    assert parsed.link_type == LINK_TYPE
    input_entity = SimpleNamespace(
        ensure_update_access=AsyncMock(side_effect=ForbiddenException())
    )
    output_entity = SimpleNamespace(ensure_update_access=AsyncMock())
    monkeypatch.setattr(
        FolderEntity, "load", AsyncMock(side_effect=[input_entity, output_entity])
    )
    await links._ensure_delete_access(
        scoped_manager, "project_b", "folder", "folder", INPUT_ID, OUTPUT_ID
    )
    output_entity.ensure_update_access.assert_awaited_once_with(scoped_manager)


@pytest.mark.parametrize(
    "link_type,input_id,output_id",
    [("invalid", INPUT_ID, OUTPUT_ID), (LINK_TYPE, INPUT_ID, INPUT_ID)],
)
async def test_manager_link_validation_still_applies(
    scoped_manager: UserEntity, link_type: str, input_id: str, output_id: str
) -> None:
    with pytest.raises(BadRequestException):
        links._validate_link(
            links.CreateLinkRequestModel(
                input=input_id, output=output_id, link_type=link_type
            ),
            scoped_manager,
            "project_a",
        )


@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
@pytest.mark.parametrize("resolver", ["entity", "project"])
async def test_graphql_links_follow_project_scope(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    project_name: str,
    resolver: str,
) -> None:
    async def iterate(*args: Any):
        yield {
            "id": "c" * 32,
            "name": None,
            "input_id": INPUT_ID,
            "output_id": OUTPUT_ID,
            "input_type": "folder",
            "output_type": "folder",
            "link_type": LINK_TYPE if resolver == "entity" else "reference",
            "author": "another_user",
            "data": {},
            "created_at": datetime.now(UTC),
            "creation_order": 1,
        }

    monkeypatch.setattr(Postgres, "iterate", iterate)
    root = SimpleNamespace(project_name=project_name, id=INPUT_ID)
    info = SimpleNamespace(context={"user": scoped_manager})
    if resolver == "entity":
        result = await get_links(root, info, direction=None, link_types=None)
    else:
        result = await get_project_links(root, info)

    assert len(result.edges) == 1
    checker = info.context["access_checker"]
    assert checker["allowed/child"]
    assert checker["restricted/child"] is (project_name == "project_a")
    if resolver == "project":
        assert result.edges[0].author == (
            "another_user" if project_name == "project_a" else None
        )

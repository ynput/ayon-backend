from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request, Response

from api.files import files
from api.thumbnails import thumbnails
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.entities import UserEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.helpers.thumbnails.thumbnail_acl import ensure_accessible

FILE_ID = "a" * 32


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("lead", "_"): Permissions.from_record(
                {"read": {"enabled": True, "access_list": []}}
            ),
            ("lead", "project_a"): Permissions.from_record(
                {
                    "project": {"manage": True},
                    "read": {"enabled": True, "access_list": []},
                }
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
def media(monkeypatch: pytest.MonkeyPatch):
    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield

    storage = SimpleNamespace(
        handle_upload=AsyncMock(return_value=4), delete_file=AsyncMock()
    )
    monkeypatch.setattr(files.Postgres, "transaction", transaction)
    monkeypatch.setattr(
        files.Postgres, "fetch", AsyncMock(return_value=[{"author": "another_user"}])
    )
    monkeypatch.setattr(files.Postgres, "execute", AsyncMock())
    monkeypatch.setattr(files.Storages, "project", AsyncMock(return_value=storage))
    monkeypatch.setattr(files, "create_project_file_record", AsyncMock())
    return storage


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action",
    ["overwrite", "delete", "thumbnail_read", "thumbnail_write", "thumbnail_acl"],
)
@pytest.mark.parametrize(
    "scope",
    ["managed", "other", "guest", "unassigned", "isManager", "isAdmin", "isService"],
)
async def test_media_management_scope(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    media,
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
    # Guest membership is managed separately; isolate the ownership/thumbnail gate.
    if scope == "guest":
        monkeypatch.setattr(scoped_manager, "ensure_project_access", AsyncMock())
    read_body = AsyncMock(return_value=b"data")
    store = AsyncMock(return_value=[])
    retrieve = AsyncMock(return_value=Response(b"data"))
    monkeypatch.setattr(thumbnails, "body_from_request", read_body)
    monkeypatch.setattr(thumbnails, "store_thumbnail", store)
    monkeypatch.setattr(thumbnails, "_retrieve_thumbnail", retrieve)
    request = Request({"type": "http"})

    async def invoke():
        if action == "overwrite":
            return await files.upload_project_file(
                project_name,
                request,
                scoped_manager,
                "file.txt",
                "text/plain",
                x_file_id=FILE_ID,
            )
        if action == "delete":
            return await files.delete_project_file(
                project_name, FILE_ID, scoped_manager
            )
        if action == "thumbnail_read":
            return await thumbnails.get_thumbnail(
                scoped_manager,
                project_name,
                FILE_ID,
                placeholder="none",
                original=False,
            )
        if action == "thumbnail_write":
            return await thumbnails.update_thumbnail(
                request, scoped_manager, project_name, FILE_ID, "image/png"
            )
        return await ensure_accessible(
            {"project_name": project_name, "path": "restricted/child"}, scoped_manager
        )

    allowed = scope in ("managed", "isManager", "isAdmin", "isService")
    if allowed:
        await invoke()
        if action == "overwrite":
            media.handle_upload.assert_awaited_once()
        elif action == "delete":
            media.delete_file.assert_awaited_once_with(FILE_ID)
        elif action == "thumbnail_read":
            retrieve.assert_awaited_once()
        elif action == "thumbnail_write":
            store.assert_awaited_once()
    else:
        with pytest.raises(ForbiddenException):
            await invoke()
        media.handle_upload.assert_not_awaited()
        media.delete_file.assert_not_awaited()
        read_body.assert_not_awaited()
        store.assert_not_awaited()
        retrieve.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["overwrite", "delete", "new"])
async def test_ordinary_file_ownership_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    scoped_manager: UserEntity,
    media,
    action: str,
) -> None:
    monkeypatch.setattr(
        files.Postgres,
        "fetch",
        AsyncMock(return_value=[{"author": scoped_manager.name}]),
    )
    if action == "delete":
        await files.delete_project_file("project_b", FILE_ID, scoped_manager)
        media.delete_file.assert_awaited_once_with(FILE_ID)
    else:
        result = await files.upload_project_file(
            "project_b",
            Request({"type": "http"}),
            scoped_manager,
            "file.txt",
            "text/plain",
            x_file_id=FILE_ID if action == "overwrite" else None,
        )
        assert len(result.id) == 32
        media.handle_upload.assert_awaited_once()


@pytest.mark.anyio
async def test_ordinary_thumbnail_path_access_unchanged(
    monkeypatch: pytest.MonkeyPatch, scoped_manager: UserEntity
) -> None:
    monkeypatch.setitem(
        AccessGroups.access_groups,
        ("lead", "project_b"),
        Permissions.from_record(
            {
                "read": {
                    "enabled": True,
                    "access_list": [{"access_type": "hierarchy", "path": "/allowed"}],
                }
            }
        ),
    )
    await ensure_accessible(
        {"project_name": "project_b", "path": "allowed/child"}, scoped_manager
    )
    with pytest.raises(ForbiddenException):
        await ensure_accessible(
            {"project_name": "project_b", "path": "restricted/child"}, scoped_manager
        )

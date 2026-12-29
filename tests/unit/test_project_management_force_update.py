from unittest.mock import AsyncMock

import pytest

from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.entities import FolderEntity, UserEntity
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.operations.project_level import entity_update
from ayon_server.operations.project_level.hooks import OperationHooks
from ayon_server.operations.project_level.models import OperationModel


@pytest.mark.anyio
@pytest.mark.parametrize(
    "role,project_name,force,allowed",
    [
        ("user", "project_a", True, True),
        ("user", "project_b", True, False),
        ("user", "project_b", False, True),
        ("guest", "project_a", True, False),
        ("restricted", "project_b", True, False),
        ("unassigned", "project_b", True, False),
        ("isManager", "project_b", True, True),
        ("isAdmin", "project_b", True, True),
        ("isService", "project_b", True, True),
        ("internal", "project_b", True, True),
    ],
)
async def test_force_update_authorization(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    project_name: str,
    force: bool,
    allowed: bool,
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("artist", "_"): Permissions.from_record(
                {
                    "project": {"force_delete": True},
                    "update": {"enabled": role == "restricted", "access_list": []},
                }
            ),
            ("artist", "project_a"): Permissions.from_record(
                {"project": {"manage": True}}
            ),
        },
    )
    user = UserEntity(
        {
            "name": "artist",
            "data": {
                role: True,
                "isGuest": role == "guest",
                "accessGroups": (
                    {}
                    if role == "unassigned"
                    else {"project_a": ["artist"], "project_b": ["artist"]}
                ),
            },
        },
        exists=True,
    )
    folder = FolderEntity(project_name, {"name": "shot"})
    monkeypatch.setattr(FolderEntity, "load", AsyncMock(return_value=folder))
    monkeypatch.setattr(OperationHooks, "hooks", lambda: [])
    monkeypatch.setattr(folder, "pre_save", AsyncMock())
    execute = AsyncMock()
    monkeypatch.setattr(entity_update.Postgres, "execute", execute)
    monkeypatch.setattr(entity_update.entity_indexer, "enqueue", AsyncMock())
    operation = OperationModel(
        type="update",
        entity_type="folder",
        entity_id=folder.id,
        data={"label": "Updated"},
        force=force,
    )

    if allowed:
        entity_id, _, status = await entity_update.update_project_level_entity(
            FolderEntity, project_name, operation, None if role == "internal" else user
        )
        assert entity_id == folder.id
        assert status == 204
        assert folder.payload.label == "Updated"
        execute.assert_awaited_once()
    else:
        with pytest.raises(ForbiddenException):
            await entity_update.update_project_level_entity(
                FolderEntity, project_name, operation, user
            )
        execute.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    "changes",
    [{"name": "renamed"}, {"folder_type": "Sequence"}, {"parent_id": "b" * 32}],
)
async def test_published_folder_changes_require_force(
    monkeypatch: pytest.MonkeyPatch, force: bool, changes: dict[str, str]
) -> None:
    folder = FolderEntity("project_a", {"name": "shot", "has_versions": True})
    monkeypatch.setattr(folder, "get_folder_descendant_ids", AsyncMock(return_value=[]))
    operation = OperationModel(
        type="update",
        entity_type="folder",
        entity_id=folder.id,
        data=changes,
        force=force,
    )

    if force:
        await entity_update.sanitize_folder_update(folder, operation, changes)
    else:
        with pytest.raises(ForbiddenException, match="published versions"):
            await entity_update.sanitize_folder_update(folder, operation, changes)


@pytest.mark.anyio
@pytest.mark.parametrize("parent", ["self", "descendant"])
async def test_force_update_preserves_hierarchy_validation(
    monkeypatch: pytest.MonkeyPatch, parent: str
) -> None:
    folder = FolderEntity("project_a", {"name": "shot"})
    descendant_id = "b" * 32
    monkeypatch.setattr(
        folder, "get_folder_descendant_ids", AsyncMock(return_value=[descendant_id])
    )
    changes = {"parent_id": folder.id if parent == "self" else descendant_id}
    operation = OperationModel(
        type="update",
        entity_type="folder",
        entity_id=folder.id,
        data=changes,
        force=True,
    )

    with pytest.raises(BadRequestException):
        await entity_update.sanitize_folder_update(folder, operation, changes)

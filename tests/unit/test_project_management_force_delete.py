from unittest.mock import AsyncMock

import pytest

from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.entities import FolderEntity, UserEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.operations.project_level.entity_delete import (
    delete_project_level_entity,
)
from ayon_server.operations.project_level.models import OperationModel


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scope,force,standalone,restricted,allowed",
    [
        ("managed", True, False, True, True),
        ("other", True, False, False, False),
        ("other", True, True, False, True),
        ("other", True, True, True, False),
        ("other", False, False, False, True),
        ("other", False, False, True, False),
        ("guest", True, False, False, False),
        ("unassigned", True, False, False, False),
        ("isManager", True, False, True, True),
        ("isAdmin", True, False, True, True),
        ("isService", True, False, True, True),
        ("internal", True, False, True, True),
    ],
)
async def test_force_delete_authorization(
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    force: bool,
    standalone: bool,
    restricted: bool,
    allowed: bool,
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("artist", "_"): Permissions.from_record(
                {
                    "project": {"force_delete": standalone},
                    "delete": {"enabled": restricted, "access_list": []},
                }
            ),
            ("artist", "project_a"): Permissions.from_record(
                {
                    "project": {"manage": True},
                    "delete": {"enabled": restricted, "access_list": []},
                }
            ),
        },
    )
    project_name = "project_a" if scope in ("managed", "guest") else "project_b"
    user = UserEntity(
        {
            "name": "artist",
            "data": {
                "isGuest": scope == "guest",
                "isManager": scope == "isManager",
                "isAdmin": scope == "isAdmin",
                "isService": scope == "isService",
                "accessGroups": (
                    {} if scope == "unassigned" else {project_name: ["artist"]}
                ),
            },
        },
        exists=True,
    )
    folder = FolderEntity(project_name, {"name": "shot"})
    load = AsyncMock(return_value=folder)
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(FolderEntity, "load", load)
    monkeypatch.setattr(folder, "delete", delete)
    operation = OperationModel(
        type="delete", entity_type="folder", entity_id=folder.id, force=force
    )

    if allowed:
        entity_id, events, status = await delete_project_level_entity(
            FolderEntity, project_name, operation, None if scope == "internal" else user
        )
        assert entity_id == folder.id
        assert status == 204
        assert events[0]["topic"] == "entity.folder.deleted"
        assert events[0]["project"] == project_name
        delete.assert_awaited_once_with(force=force, auto_commit=False)
    else:
        with pytest.raises(ForbiddenException):
            await delete_project_level_entity(
                FolderEntity, project_name, operation, user
            )
        delete.assert_not_awaited()

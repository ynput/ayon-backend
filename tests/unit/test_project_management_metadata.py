from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from api.projects import projects
from api.teams import teams
from api.teams.models import TeamMemberModel, TeamModel, TeamPutModel
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.entities import UserEntity
from ayon_server.exceptions import ForbiddenException

pytestmark = pytest.mark.anyio


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("lead", "_"): Permissions(),
            ("lead", "project_a"): Permissions.from_record(
                {"project": {"manage": True}}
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
def project(monkeypatch: pytest.MonkeyPatch):
    project = SimpleNamespace(
        data={"teams": [{"name": "lighting", "members": [{"name": "artist"}]}]},
        patch=Mock(),
        save=AsyncMock(),
    )
    monkeypatch.setattr(projects.ProjectEntity, "load", AsyncMock(return_value=project))
    monkeypatch.setattr(projects, "build_project_change_events", lambda *args: [])
    return project


@pytest.mark.parametrize(
    "payload",
    [
        {"label": "Updated"},
        {"attrib": {"description": "Updated"}},
        {"folderTypes": []},
        {"taskTypes": []},
        {"linkTypes": []},
        {"statuses": []},
        {"tags": []},
    ],
)
async def test_scoped_metadata_updates(
    scoped_manager: UserEntity, project: Any, payload: dict[str, Any]
) -> None:
    patch = projects.ProjectPatchModel(**payload)

    await projects.update_project(patch, scoped_manager, "project_a")

    project.patch.assert_called_once()
    project.save.assert_awaited_once()


@pytest.mark.parametrize(
    "payload",
    [
        {"code": "NEW"},
        {"library": True},
        {"active": False},
        {"config": {}},
        {"data": {"teams": []}},
        {"label": "Updated", "active": True},
    ],
)
async def test_reserved_metadata_fields_require_global_management(
    scoped_manager: UserEntity, project: Any, payload: dict[str, Any]
) -> None:
    with pytest.raises(ForbiddenException, match="Only global managers"):
        await projects.update_project(
            projects.ProjectPatchModel(**payload), scoped_manager, "project_a"
        )

    project.patch.assert_not_called()
    project.save.assert_not_awaited()


@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
async def test_global_manager_retains_reserved_metadata_updates(
    scoped_manager: UserEntity, project: Any, role: str
) -> None:
    scoped_manager.data[role] = True
    await projects.update_project(
        projects.ProjectPatchModel(active=False, config={}),
        scoped_manager,
        "project_b",
    )
    project.save.assert_awaited_once()


@pytest.mark.parametrize("scope", ["other", "guest", "unassigned"])
async def test_metadata_scope(
    scoped_manager: UserEntity, project: Any, scope: str
) -> None:
    scoped_manager.data["isGuest"] = scope == "guest"
    project_name = {
        "other": "project_b",
        "guest": "project_a",
        "unassigned": "missing",
    }[scope]
    with pytest.raises(ForbiddenException):
        await projects.update_project(
            projects.ProjectPatchModel(label="Updated"), scoped_manager, project_name
        )
    project.save.assert_not_awaited()


@pytest.mark.parametrize(
    "action",
    [
        "save_team",
        "save_team_member",
        "delete_team",
        "delete_team_member",
        "update_teams",
    ],
)
@pytest.mark.parametrize("scope", ["managed", "other", "guest", "global", "unassigned"])
async def test_team_management_scope(
    scoped_manager: UserEntity, project: Any, action: str, scope: str
) -> None:
    scoped_manager.data["isGuest"] = scope == "guest"
    scoped_manager.data["isManager"] = scope == "global"
    project_name = (
        "project_b"
        if scope == "other"
        else "missing"
        if scope == "unassigned"
        else "project_a"
    )
    kwargs: dict[str, Any] = {
        "project_name": project_name,
        "current_user": scoped_manager,
    }
    if action == "update_teams":
        kwargs["payload"] = [TeamModel(name="lighting", members=[])]
    else:
        kwargs["team_name"] = "lighting"
    if action == "save_team":
        kwargs["team"] = TeamPutModel(members=[])
    elif action == "save_team_member":
        kwargs["member_name"] = "artist"
        kwargs["member"] = TeamMemberModel(name="artist", leader=True)
    elif action == "delete_team_member":
        kwargs["member_name"] = "artist"

    if scope in ("managed", "global"):
        await getattr(teams, action)(**kwargs)
        project.save.assert_awaited_once()
        if action == "delete_team":
            assert project.data["teams"] == []
        elif action == "save_team_member":
            assert project.data["teams"][0]["members"] == [
                {"name": "artist", "leader": True}
            ]
        else:
            assert project.data["teams"][0]["members"] == []
    else:
        with pytest.raises(ForbiddenException):
            await getattr(teams, action)(**kwargs)
        project.save.assert_not_awaited()


@pytest.mark.parametrize("action", ["delete", "rename"])
async def test_project_lifecycle_remains_global_only(
    scoped_manager: UserEntity, project: Any, action: str
) -> None:
    with pytest.raises(ForbiddenException):
        if action == "delete":
            await projects.delete_project(scoped_manager, "project_a")
        else:
            await projects.rename_project(
                scoped_manager,
                "project_a",
                projects.RenameProjectRequestModel(name="renamed"),
            )
    project.save.assert_not_awaited()

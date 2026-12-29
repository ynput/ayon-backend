from typing import Any

import pytest

from api.review.listing import get_reviewables
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions
from ayon_server.entities import FolderEntity, UserEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.graphql.utils import process_attrib_data
from ayon_server.lib.postgres import Postgres


@pytest.fixture
def scoped_manager(monkeypatch: pytest.MonkeyPatch) -> UserEntity:
    restricted = {
        "attrib_read": {"enabled": True, "attributes": ["fps"]},
        "attrib_write": {"enabled": True, "attributes": ["fps"], "fields": []},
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
            "data": {
                "defaultAccessGroups": ["lead"],
                "accessGroups": {"project_a": ["lead"], "project_b": ["lead"]},
            },
        },
        exists=True,
    )


@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
def test_rest_and_graphql_attribute_visibility(
    scoped_manager: UserEntity, project_name: str
) -> None:
    folder = FolderEntity(
        project_name,
        {"name": "shot", "attrib": {"fps": 24, "description": "Private"}},
    )
    original = folder.attrib.model_dump()

    rest = folder.as_user(scoped_manager).attrib.model_dump()
    graphql = process_attrib_data(
        original, user=scoped_manager, project_name=project_name
    )

    expected = original if project_name == "project_a" else {"fps": 24}
    assert rest == expected
    assert graphql == expected
    assert folder.attrib.model_dump() == original


@pytest.mark.parametrize("project_name", ["project_a", "project_b"])
@pytest.mark.parametrize(
    "patch",
    [
        {"attrib": {"description": "Updated"}},
        {"label": "Updated"},
    ],
)
def test_attribute_and_field_write_scope(
    scoped_manager: UserEntity, project_name: str, patch: dict[str, Any]
) -> None:
    folder = FolderEntity(project_name, {"name": "shot"})
    patch_data = folder.model.patch_model(**patch)

    if project_name == "project_a":
        folder.patch(patch_data, user=scoped_manager)
        if "attrib" in patch:
            assert folder.attrib.description == "Updated"
        else:
            assert folder.payload.label == "Updated"
    else:
        with pytest.raises(ForbiddenException, match="not allowed to modify"):
            folder.patch(patch_data, user=scoped_manager)


def test_regular_user_keeps_explicit_attribute_write_permission(
    scoped_manager: UserEntity,
) -> None:
    folder = FolderEntity("project_b", {"name": "shot"})

    folder.patch(folder.model.patch_model(attrib={"fps": 25}), user=scoped_manager)

    assert folder.attrib.fps == 25


@pytest.mark.parametrize("project_name", [None, "", "_"])
def test_projectless_graphql_attributes_are_not_elevated(
    scoped_manager: UserEntity, project_name: str | None
) -> None:
    if project_name is not None:
        scoped_manager.data["accessGroups"][project_name] = ["lead"]
    result = process_attrib_data(
        {"fps": 24, "description": "Private"},
        user=scoped_manager,
        project_name=project_name,
    )

    assert result == {"fps": 24}


def test_user_attributes_are_not_elevated(scoped_manager: UserEntity) -> None:
    target = UserEntity(
        {"name": "another_user", "attrib": {"email": "private@example.com"}},
        exists=True,
    )

    assert target.as_user(scoped_manager).attrib.email is None
    with pytest.raises(ForbiddenException, match="not allowed to modify email"):
        target.patch(
            target.model.patch_model(attrib={"email": "updated@example.com"}),
            user=scoped_manager,
        )


def test_trusted_calculated_attributes_remain_writable(
    scoped_manager: UserEntity,
) -> None:
    folder = FolderEntity("project_b", {"name": "shot"})

    folder.patch(
        folder.model.patch_model(attrib={"description": "Calculated"}),
        user=scoped_manager,
        calculated_attributes={"description"},
    )

    assert folder.attrib.description == "Calculated"


def test_attribute_access_requires_membership(scoped_manager: UserEntity) -> None:
    folder = FolderEntity("unassigned", {"name": "shot"})

    with pytest.raises(ForbiddenException, match="No access group assigned"):
        folder.as_user(scoped_manager)
    with pytest.raises(ForbiddenException, match="No access group assigned"):
        folder.patch(
            folder.model.patch_model(attrib={"description": "Updated"}),
            user=scoped_manager,
        )
    with pytest.raises(ForbiddenException, match="No access group assigned"):
        process_attrib_data(
            {"description": "Private"},
            user=scoped_manager,
            project_name="unassigned",
        )


def test_guest_attributes_are_not_elevated(scoped_manager: UserEntity) -> None:
    scoped_manager.data["isGuest"] = True
    folder = FolderEntity(
        "project_a", {"name": "shot", "attrib": {"fps": 24, "description": "Private"}}
    )

    assert folder.as_user(scoped_manager).attrib.model_dump() == {"fps": 24}
    assert process_attrib_data(
        {"fps": 24, "description": "Private", "fullName": "Guest"},
        user=scoped_manager,
        project_name="project_a",
    ) == {"fullName": "Guest"}
    with pytest.raises(ForbiddenException):
        folder.patch(
            folder.model.patch_model(attrib={"description": "Updated"}),
            user=scoped_manager,
        )


@pytest.mark.parametrize("role", ["isManager", "isAdmin", "isService"])
def test_global_manager_attributes_unchanged(role: str) -> None:
    user = UserEntity({"name": "manager", "data": {role: True}}, exists=True)
    folder = FolderEntity(
        "unassigned", {"name": "shot", "attrib": {"description": "Private"}}
    )

    assert folder.as_user(user).attrib.description == "Private"
    assert process_attrib_data({"description": "Private"}, user=user) == {
        "description": "Private"
    }
    folder.patch(folder.model.patch_model(attrib={"description": "Updated"}), user=user)
    assert folder.attrib.description == "Updated"


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["managed", "restricted", "guest", "global"])
async def test_reviewable_attribute_visibility(
    scoped_manager: UserEntity, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    project_name = "project_b" if scope == "restricted" else "project_a"
    scoped_manager.data["isGuest"] = scope == "guest"
    scoped_manager.data["isManager"] = scope == "global"
    attrib = {"fps": 24, "description": "Private"}

    async def iterate(*args: Any, **kwargs: Any):
        yield {
            "version_id": "a" * 32,
            "version": 1,
            "version_status": "In Review",
            "version_attrib": dict(attrib),
            "product_id": "b" * 32,
            "product_name": "renderMain",
            "product_type": "render",
            "file_id": None,
        }

    monkeypatch.setattr(Postgres, "iterate", iterate)
    result = await get_reviewables(
        project_name, version_id="a" * 32, user=scoped_manager
    )

    expected = (
        {} if scope == "guest" else {"fps": 24} if scope == "restricted" else attrib
    )
    assert len(result) == 1
    assert result[0].attrib == expected

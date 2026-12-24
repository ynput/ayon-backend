"""Users listing must not leak users or login details to other users."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from ayon_server.entities import UserEntity
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.graphql.nodes.user import user_from_record
from ayon_server.graphql.resolvers.users import get_users

pytestmark = pytest.mark.anyio


def make_info(projects: list[str]) -> Any:
    user = UserEntity(
        payload={
            "name": "alice",
            "data": {"accessGroups": {p: ["artist"] for p in projects}},
        },
        exists=True,
    )
    return type("Info", (), {"context": {"user": user}})()


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"projects": []},
        {"projects": [], "emails": ["bob@example.com"]},
        {"project_name": "secretproj"},
        {"projects": ["myproj", "secretproj"]},
    ],
)
async def test_users_listing_requires_access(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ForbiddenException):
        await get_users(None, make_info(["myproj"]), **kwargs)


@pytest.mark.parametrize(
    "viewer, viewer_data, visible",
    [
        ("alice", {}, False),
        ("svc", {}, True),
        ("boss", {"isManager": True}, True),
    ],
)
async def test_login_details_hidden_from_others(
    viewer: str, viewer_data: dict[str, Any], visible: bool
) -> None:
    now = datetime.now(UTC)
    record = {
        "name": "svc",
        "active": True,
        "created_at": now,
        "updated_at": now,
        "attrib": {},
        "data": {"password": "hash", "apiKeyPreview": "0123***cdef"},
    }
    current = UserEntity(payload={"name": viewer, "data": viewer_data}, exists=True)
    node = await user_from_record(None, record, {"user": current})
    assert node.has_password is visible
    assert (node.apiKeyPreview == "0123***cdef") is visible


def make_directory_info(**data: Any) -> Any:
    """A user who can list the whole user directory"""
    user = UserEntity(payload={"name": "alice", "data": data}, exists=True)
    user.check_permissions = lambda *args, **kwargs: None  # type: ignore
    return type("Info", (), {"context": {"user": user}})()


def condition(key: str, operator: str, value: Any = None) -> str:
    return json.dumps(
        {"conditions": [{"key": key, "operator": operator, "value": value}]}
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sort_by": ["email"]},
        {"sort_by": ["-hasPassword"]},
        {"sort_by": ["name", "hasPassword"]},
        {"filter": condition("attrib.email", "like", "%bob%")},
        # other spellings of the same key
        {"filter": condition("attrib/email", "like", "%bob%")},
        {"filter": condition("Attrib. email", "like", "%bob%")},
        {"filter": condition("hasPassword", "eq", True)},
        {"filter": condition("has_password", "eq", True)},
        {
            "filter": json.dumps(
                {
                    "operator": "or",
                    "conditions": [
                        {"key": "active", "value": True},
                        {"conditions": [{"key": "attrib.email", "value": "a@b.c"}]},
                    ],
                }
            )
        },
    ],
)
async def test_manager_only_fields(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ForbiddenException):
        await get_users(None, make_directory_info(), **kwargs)


@pytest.mark.parametrize(
    "filter",
    [
        "{",
        "[]",
        "1",
        condition("data.password", "like", "%"),
        condition("data", "notnull"),
        condition("attrib", "notnull"),
        condition("attrib.developerMode", "eq", "x"),
        condition("name' OR 1=1 --", "eq", "x"),
        condition("name", "re", "("),
        condition("name", "gt", "a"),
        condition("name", "eq", 1),
        condition("name", "eq", []),
        condition("attrib.fullName", "ne", []),
        condition("name", "like", ["a"]),
        condition("userPool", "in", "a"),
        condition("defaultAccessGroups", "eq", "artist"),
        condition("defaultAccessGroups", "eq", ["artist"]),
        condition("defaultAccessGroups", "includes", ["artist"]),
        condition("accessLevel", "in", [1]),
        condition("active", "eq", "true' OR 'a'='a"),
        condition("active", "eq", 1),
        condition("defaultAccessGroups", "like", "a"),
        condition("accessGroups", "includesany", "artist"),
    ],
)
async def test_invalid_filter(filter: str) -> None:
    with pytest.raises(BadRequestException):
        await get_users(None, make_directory_info(isAdmin=True), filter=filter)


async def test_invalid_sort_key() -> None:
    with pytest.raises(BadRequestException):
        await get_users(None, make_directory_info(isAdmin=True), sort_by=["password"])

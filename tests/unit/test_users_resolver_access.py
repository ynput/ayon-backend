"""Users listing must not leak users or login details to other users."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from ayon_server.entities import UserEntity
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.graphql.nodes.user import user_from_record
from ayon_server.graphql.resolvers.field_stats import (
    MetricTargetInput,
    StatsAggregation,
)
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
        {"sort_by": ["name", "-email"]},
        {"sort_by": ["attrib.fullName"]},
        {"sort_by": ["-userPool"]},
        {"sort_by": ["attrib.phone"]},
        {"filter": condition("name", "eq", "bob")},
        {"filter": condition("attrib.email", "like", "%bob%")},
        {"filter": "{}"},
    ],
)
async def test_only_managers_filter_and_sort(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ForbiddenException):
        await get_users(None, make_directory_info(), **kwargs)
    with pytest.raises(ForbiddenException):
        await get_users(None, make_info(["myproj"]), projects=["myproj"], **kwargs)


@pytest.mark.parametrize(
    "filter",
    [
        # secrets
        condition("data.password", "like", "%"),
        condition("data/password", "like", "%"),
        condition("Data. password", "like", "%"),
        condition("data", "notnull"),
        condition("password", "notnull"),
        # injections
        condition("name' OR 1=1 --", "eq", "x"),
        condition("attrib.phone' OR 1=1 --", "eq", "x"),
    ],
)
async def test_refused_filter(filter: str) -> None:
    with pytest.raises(ValueError):
        await get_users(None, make_directory_info(isAdmin=True), filter=filter)


@pytest.mark.parametrize(
    "sort_key", ["password", "data.password", "attrib", "attrib.phone' DESC --"]
)
async def test_refused_sort_key(sort_key: str) -> None:
    with pytest.raises(BadRequestException):
        await get_users(None, make_directory_info(isAdmin=True), sort_by=[sort_key])


def stats_of(field: str, aggregation: str = "filled") -> dict[str, Any]:
    target = MetricTargetInput(
        field=field, aggregations=[StatsAggregation(aggregation)]
    )
    return {"calculate_specific_statistics": [target]}


@pytest.mark.parametrize(
    "field", ["active", "access_level", "has_password", "attrib.email", "attrib.phone"]
)
async def test_only_managers_get_statistics(field: str) -> None:
    with pytest.raises(ForbiddenException):
        await get_users(None, make_directory_info(), **stats_of(field))


@pytest.mark.parametrize(
    "field",
    [
        "data",
        "access_groups",
        "data.password",
        "attrib",
        "nope",
        "attrib.a.b",
        "attrib.a' --",
    ],
)
async def test_refused_statistics_field(field: str) -> None:
    with pytest.raises(BadRequestException):
        await get_users(None, make_directory_info(isAdmin=True), **stats_of(field))


@pytest.mark.parametrize(
    "field", ["name", "attrib.email", "access_level", "default_access_groups"]
)
@pytest.mark.parametrize("aggregation", ["sum", "checked"])
async def test_refused_aggregation(field: str, aggregation: str) -> None:
    kwargs = stats_of(field, aggregation)
    with pytest.raises(BadRequestException):
        await get_users(None, make_directory_info(isAdmin=True), **kwargs)

"""Filtering, sorting and paging of the users in Postgres.

What is accepted from whom is tested in
tests/unit/test_users_resolver_access.py
"""

import json
import time
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest

from ayon_server.lib.postgres import Postgres

DAY = 24 * 3600
PREFIX = f"inttest_{uuid4().hex[:8]}_"

# name: active, attrib, data
USERS: dict[str, tuple[bool, dict[str, Any], dict[str, Any]]] = {
    "ada": (
        True,
        {"fullName": "Ada O'Neil", "email": "ada@example.com"},
        {"isAdmin": True, "isManager": True, "password": "hash", "userPool": "p2"},
    ),
    "bob": (
        True,
        {"fullName": "Bob 100%", "email": "bob@example.com"},
        {
            "isManager": True,
            "password": "hash",
            "userPool": "p1",
            "inviteAcceptedAt": time.time(),
        },
    ),
    "cyd": (
        False,
        {"fullName": "Cyd"},
        {
            "defaultAccessGroups": ["artist", "lead"],
            "accessGroups": {"projA": ["artist"], "projB": ["lead"]},
            "inviteRequest": {"time": time.time() - DAY, "token": "x"},
            "userPool": "gone",
        },
    ),
    "dan": (
        True,
        {"email": "dan@example.com"},
        {
            "defaultAccessGroups": ["artist"],
            "accessGroups": {"projA": [], "projB": ["artist"]},
            "inviteRequest": {"time": time.time() - 8 * DAY, "token": "x"},
            "password": "",
        },
    ),
    "eve": (True, {}, {"defaultAccessGroups": None, "accessGroups": None}),
    # a name that looks like a timestamp must not turn the others into ones
    "svc": (True, {"fullName": "2026-01-01T00:00:00Z"}, {"isService": True}),
    "sup": (True, {}, {"isSupport": True}),
}

ATTRIB_VALUES: dict[str, dict[str, Any]] = {
    "ada": {
        "level": 10,
        "rate": 1.2345678901234567,
        "remote": True,
        "skills": ["fx", "comp"],
    },
    "bob": {
        "level": 9,
        "rate": 1.2345678901234569,
        "remote": False,
        "skills": ["comp"],
    },
    "cyd": {"level": 100, "rate": 2, "skills": []},
    "dan": {"floors": [2, 3]},
    "svc": {
        "site": "",
        # before the start of ada, but not as text
        "start": "2026-02-01T01:00:00.123456+02:00",
        "floors": [10],
    },
}
ATTRIB_VALUES["ada"] |= {"site": "Rome", "start": "2026-02-01T00:00:00Z"}
ATTRIB_VALUES["bob"] |= {"site": "Oslo", "start": "2026-01-01T00:00:00Z"}
ATTRIB_VALUES["cyd"] |= {"site": "O'Hare"}
for _name, _values in ATTRIB_VALUES.items():
    USERS[_name][1].update(_values)

SITES = [{"value": value, "label": value} for value in ("Rome", "Oslo")]
ATTRIBUTES: dict[str, dict[str, Any]] = {
    "level": {"type": "integer"},
    "rate": {"type": "float"},
    "remote": {"type": "boolean"},
    "skills": {"type": "list_of_strings"},
    "floors": {"type": "list_of_integers"},
    "site": {"type": "string", "enum": SITES},
    "start": {"type": "datetime"},
}

ALL = ["ada", "bob", "cyd", "dan", "eve", "svc"]  # without the support user


@pytest.fixture(scope="module", autouse=True)
def users(run: Any) -> Iterator[None]:
    async def create() -> None:
        for name, (active, attrib, data) in USERS.items():
            await Postgres.execute(
                """
                INSERT INTO public.users (name, active, attrib, data)
                VALUES ($1, $2, $3, $4)
                """,
                PREFIX + name,
                active,
                attrib,
                data,
            )

    async def delete() -> None:
        await Postgres.execute(
            "DELETE FROM public.users WHERE starts_with(name, $1)", PREFIX
        )

    run(create())
    try:
        yield
    finally:
        run(delete())


@pytest.fixture(scope="module", autouse=True)
def attributes(run: Any) -> Iterator[None]:
    from ayon_server.entities.core.attrib import attribute_library

    rows = attribute_library.info_data
    attribute_library._apply(
        [
            *(row for row in rows if row["name"] not in ATTRIBUTES),
            *(
                {"name": name, "scope": ["user"], "position": 99, "data": data}
                for name, data in ATTRIBUTES.items()
            ),
        ]
    )
    yield
    attribute_library._apply(rows)


@pytest.fixture(autouse=True)
def pools(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from ayon_server.helpers.auth_utils import AuthUtils, UserPoolModel

    async def get_user_pools() -> list[UserPoolModel]:
        return [
            UserPoolModel(
                id=id,
                label=label,
                type="fixed",
                valid=True,
                note="",
                exp=0,
                max=9,
                used=0,
            )
            for id, label in (("p1", "Zoe's pool"), ("p2", "Artists"))
        ]

    monkeypatch.setattr(AuthUtils, "get_user_pools", staticmethod(get_user_pools))


async def _get(viewer: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    # imports ayon_server.entities (see conftest)
    from ayon_server.entities import UserEntity
    from ayon_server.graphql.resolvers.users import get_users

    data = {"isAdmin": True} if viewer is None else viewer
    user = UserEntity(payload={"name": "viewer", "data": data}, exists=True)
    user.check_permissions = lambda *args, **kwargs: None  # type: ignore
    info: Any = type("Info", (), {"context": {"user": user}})()
    kwargs.setdefault("search", PREFIX)
    return await get_users(None, info, **kwargs)


async def _names(viewer: dict[str, Any] | None = None, **kwargs: Any) -> list[str]:
    result = await _get(viewer, **kwargs)
    return [edge.node.name.removeprefix(PREFIX) for edge in result.edges]


def _filter(*conditions: tuple[Any, ...], operator: str = "and") -> str:
    return json.dumps(
        {
            "operator": operator,
            "conditions": [
                dict(zip(("key", "operator", "value"), condition))
                for condition in conditions
            ],
        }
    )


@pytest.mark.parametrize(
    "condition, expected",
    [
        (("name", "in", [f"{PREFIX}ada", f"{PREFIX}sup"]), ["ada"]),
        (("name", "ne", f"{PREFIX}ada"), ["bob", "cyd", "dan", "eve", "svc"]),
        (("name", "in", []), []),
        (("attrib.fullName", "like", "%o'n%"), ["ada"]),
        (("attrib.fullName", "contains", "100%"), ["bob"]),
        (("attrib.fullName", "isnull"), ["dan", "eve"]),
        (("attrib.email", "endswith", "@example.com"), ["ada", "bob", "dan"]),
        (("active", "eq", True), ["ada", "bob", "dan", "eve", "svc"]),
        (("active", "eq", False), ["cyd"]),
        (("active", "ne", True), ["cyd"]),
        (("hasPassword", "eq", True), ["ada", "bob"]),
        (("hasPassword", "eq", False), ["cyd", "dan", "eve", "svc"]),
        # admins are often managers too, they are listed once
        (("accessLevel", "in", ["admin"]), ["ada"]),
        (("accessLevel", "in", ["manager", "service"]), ["bob", "svc"]),
        (("accessLevel", "notin", ["user"]), ["ada", "bob", "svc"]),
        (("userPool", "in", ["p1", "gone"]), ["bob", "cyd"]),
        (("userPool", "isnull"), ["dan", "eve", "svc"]),
        (("userPool", "notnull"), ["ada", "bob", "cyd"]),
        (("userPool", "notin", ["p1"]), ["ada", "cyd", "dan", "eve", "svc"]),
        (("defaultAccessGroups", "includesany", ["artist", "x"]), ["cyd", "dan"]),
        (("defaultAccessGroups", "includesall", ["artist", "lead"]), ["cyd"]),
        (
            ("defaultAccessGroups", "excludesany", ["lead"]),
            ["ada", "bob", "dan", "eve", "svc"],
        ),
        (("defaultAccessGroups", "eq", []), ["ada", "bob", "eve", "svc"]),
        (("defaultAccessGroups", "ne", []), ["cyd", "dan"]),
        (("defaultAccessGroups", "includesany", ["it's"]), []),
        (("accessGroups", "includesany", ["artist"]), ["cyd", "dan"]),
        (("accessGroups", "includesall", ["artist", "lead"]), ["cyd"]),
        (("invitation", "in", ["accepted"]), ["bob"]),
        (("invitation", "in", ["pending"]), ["cyd"]),
        (("invitation", "in", ["expired"]), ["dan"]),
        (("invitation", "in", ["none"]), ["ada", "eve", "svc"]),
        (("attrib.level", "in", [9, 10]), ["ada", "bob"]),
        (("attrib.level", "notin", [9, 10]), ["cyd", "dan", "eve", "svc"]),
        (("attrib.level", "gt", 9), ["ada", "cyd"]),
        (("attrib.level", "isnull"), ["dan", "eve", "svc"]),
        # not rounded
        (("attrib.rate", "in", [1]), []),
        (("attrib.rate", "in", [2]), ["cyd"]),
        (("attrib.rate", "in", [2.0]), ["cyd"]),
        (("attrib.rate", "in", [1.2345678901234567, 2.0]), ["ada", "cyd"]),
        (("attrib.rate", "lte", 1.2345678901234569), ["ada", "bob"]),
        (("attrib.remote", "eq", True), ["ada"]),
        (("attrib.remote", "eq", False), ["bob", "cyd", "dan", "eve", "svc"]),
        (("attrib.remote", "ne", True), ["bob", "cyd", "dan", "eve", "svc"]),
        (("attrib.skills", "includesany", ["fx", "x"]), ["ada"]),
        (("attrib.skills", "includesall", ["comp", "fx"]), ["ada"]),
        (("attrib.skills", "includes", "comp"), ["ada", "bob"]),
        (("attrib.skills", "excludesany", ["fx"]), ["bob", "cyd", "dan", "eve", "svc"]),
        (("attrib.skills", "eq", []), ["cyd", "dan", "eve", "svc"]),
        (("attrib.skills", "ne", []), ["ada", "bob"]),
        (("attrib.floors", "includesany", [3, 10]), ["dan", "svc"]),
        (("attrib.floors", "includesall", [2, 3]), ["dan"]),
        (("attrib.floors", "excludesany", [3]), ["ada", "bob", "cyd", "eve", "svc"]),
        (("attrib.site", "in", ["Oslo", "O'Hare"]), ["bob", "cyd"]),
        (("attrib.site", "contains", "o"), ["ada", "bob", "cyd"]),
        (("attrib.site", "notlike", "%o%"), ["dan", "eve", "svc"]),
        (("attrib.start", "gte", "2026-01-15T00:00:00Z"), ["ada", "svc"]),
        (("attrib.start", "notnull"), ["ada", "bob", "svc"]),
    ],
)
def test_filter(run: Any, condition: tuple[Any, ...], expected: list[str]) -> None:
    assert run(_names(filter=_filter(condition))) == expected


def test_filter_operators(run: Any) -> None:
    conditions = ("accessLevel", "eq", "admin"), ("active", "eq", False)
    assert run(_names(filter=_filter(*conditions))) == []
    assert run(_names(filter=_filter(*conditions, operator="or"))) == ["ada", "cyd"]
    assert run(_names(filter="{}")) == ALL


def test_filter_with_search_and_statistics(run: Any) -> None:
    from ayon_server.graphql.resolvers.field_stats import (
        MetricTargetInput,
        StatsAggregation,
    )

    condition = _filter(("active", "eq", True))
    assert run(_names(filter=condition, search=f"{PREFIX}cyd,{PREFIX}dan")) == ["dan"]

    result = run(
        _get(
            filter=condition,
            calculate_specific_statistics=[
                MetricTargetInput(field="name", aggregations=[StatsAggregation.COUNT])
            ],
        )
    )
    assert result.field_stats[0].count == 5


async def _stats(field: str, *aggregations: str, **kwargs: Any) -> Any:
    from ayon_server.graphql.resolvers.field_stats import (
        MetricTargetInput,
        StatsAggregation,
    )

    target = MetricTargetInput(
        field=field, aggregations=[StatsAggregation(a) for a in aggregations]
    )
    result = await _get(calculate_specific_statistics=[target], **kwargs)
    assert len(result.field_stats) == 1
    return result.field_stats[0]


@pytest.mark.parametrize(
    "field, checked, not_checked",
    [
        ("active", 5, 1),
        ("has_password", 2, 4),
        # not set is not checked
        ("attrib.remote", 1, 5),
    ],
)
def test_boolean_statistics(
    run: Any, field: str, checked: int, not_checked: int
) -> None:
    stats = run(_stats(field, "checked", "not_checked"))
    assert (stats.checked_count, stats.not_checked_count) == (checked, not_checked)
    assert stats.checked_percentage == round(checked * 100 / 6, 2)
    assert stats.not_checked_percentage == round(not_checked * 100 / 6, 2)


@pytest.mark.parametrize(
    "field, filled, expected",
    [
        ("access_level", 6, {"admin": 1, "manager": 1, "service": 1, "user": 3}),
        ("invitation", 6, {"accepted": 1, "pending": 1, "expired": 1, "none": 3}),
        ("default_access_groups", 2, {"artist": 1, "artist,lead": 1}),
        ("access_groups", 2, {"artist": 1, "artist,lead": 1}),
        ("user_pool", 3, {"p1": 1, "p2": 1, "gone": 1}),
        ("attrib.site", 3, {"Rome": 1, "Oslo": 1, "O'Hare": 1}),
    ],
)
def test_distribution_statistics(
    run: Any, field: str, filled: int, expected: dict[str, int]
) -> None:
    stats = run(_stats(field, "filled", "not_filled", "distribution"))
    assert (stats.value_filled_count, stats.value_not_filled_count) == (
        filled,
        6 - filled,
    )
    distribution = {
        ",".join(value) if isinstance(value, list) else value: item["count"]
        for item in stats.distribution
        if (value := item["value"])
    }
    assert distribution == expected


def test_number_statistics(run: Any) -> None:
    stats = run(_stats("attrib.level", "min", "max", "avg", "sum"))
    assert (stats.min, stats.max, stats.avg, stats.sum) == (9, 100, 39.67, 119)

    active = _filter(("active", "eq", True))
    assert run(_stats("attrib.level", "sum", filter=active)).sum == 19


SORTINGS = {
    "name": ALL,
    "accessLevel": ["ada", "bob", "cyd", "dan", "eve", "svc"],
    # by the label, then no license or one that no longer exists
    "userPool": ["ada", "bob", "cyd", "dan", "eve", "svc"],
    "-userPool": ["cyd", "dan", "eve", "svc", "bob", "ada"],
    "defaultAccessGroups": ["ada", "bob", "eve", "svc", "dan", "cyd"],
    "hasPassword": ["cyd", "dan", "eve", "svc", "ada", "bob"],
    "active": ["cyd", "ada", "bob", "dan", "eve", "svc"],
    "-active": ["ada", "bob", "dan", "eve", "svc", "cyd"],
    "invitation": ["ada", "eve", "svc", "dan", "cyd", "bob"],
    "fullName": ["svc", "ada", "bob", "cyd", "dan", "eve"],
    "-fullName": ["dan", "eve", "cyd", "bob", "ada", "svc"],
    "email": ["ada", "bob", "dan", "cyd", "eve", "svc"],
    "attrib.fullName": ["svc", "ada", "bob", "cyd", "dan", "eve"],
    "attrib.level": ["bob", "ada", "cyd", "dan", "eve", "svc"],
    "-attrib.level": ["dan", "eve", "svc", "cyd", "ada", "bob"],
    "attrib.rate": ["ada", "bob", "cyd", "dan", "eve", "svc"],
    "attrib.remote": ["bob", "ada", "cyd", "dan", "eve", "svc"],
    "attrib.floors": ["svc", "dan", "ada", "bob", "cyd", "eve"],
    # options in their order, then the other values and none
    "attrib.site": ["ada", "bob", "cyd", "dan", "eve", "svc"],
    "-attrib.site": ["cyd", "dan", "eve", "svc", "bob", "ada"],
    "attrib.start": ["bob", "svc", "ada", "cyd", "dan", "eve"],
    "-attrib.start": ["cyd", "dan", "eve", "ada", "svc", "bob"],
}


@pytest.mark.parametrize("page_size", [1, 2])
@pytest.mark.parametrize("sort_by, expected", SORTINGS.items())
def test_sort_and_page(
    run: Any, sort_by: str, expected: list[str], page_size: int
) -> None:
    assert run(_names(sort_by=[sort_by])) == expected

    names: list[str] = []
    after = None
    for _ in range(len(expected) + 1):
        page = run(_get(sort_by=[sort_by], first=page_size, after=after))
        names.extend(edge.node.name.removeprefix(PREFIX) for edge in page.edges)
        if not page.page_info.has_next_page:
            break
        after = page.page_info.end_cursor
    assert names == expected


def test_page_with_filter_and_several_sort_keys(run: Any) -> None:
    kwargs: dict[str, Any] = {
        "filter": _filter(("accessLevel", "notin", ["service"])),
        "sort_by": ["-active", "-accessLevel"],
        "first": 2,
    }
    expected = ["dan", "eve", "bob", "ada", "cyd"]
    page = run(_get(**kwargs))
    names = [edge.node.name for edge in page.edges]
    while page.page_info.has_next_page:
        page = run(_get(**kwargs, after=page.page_info.end_cursor))
        names.extend(edge.node.name for edge in page.edges)
    assert names == [PREFIX + name for name in expected]


def test_listing_without_licenses(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from ayon_server.helpers.auth_utils import AuthUtils

    async def get_user_pools() -> list[Any]:
        return []

    monkeypatch.setattr(AuthUtils, "get_user_pools", staticmethod(get_user_pools))
    # by the ids
    expected = ["cyd", "bob", "ada", "dan", "eve", "svc"]
    assert run(_names(sort_by=["userPool"])) == expected


def test_visibility(run: Any) -> None:
    """Filters never add users the viewer cannot see otherwise"""
    support = _filter(("name", "eq", f"{PREFIX}sup"))
    assert run(_names(filter=support)) == []
    viewer = {"isSupport": True, "isManager": True}
    assert run(_names(viewer, filter=support)) == ["sup"]


@pytest.mark.parametrize("sort_by", ["name", "-name", "fullName", "-fullName"])
def test_everyone_sorts_by_visible_names(run: Any, sort_by: str) -> None:
    expected = list(reversed(ALL)) if sort_by == "-name" else SORTINGS[sort_by]
    assert run(_names({}, sort_by=[sort_by])) == expected

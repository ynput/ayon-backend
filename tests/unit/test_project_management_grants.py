from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from fastapi import BackgroundTasks

from api.access import access_groups, project_access
from api.projects import users
from ayon_server.access.access_groups import AccessGroups
from ayon_server.access.permissions import Permissions, ProjectManagementPermissions
from ayon_server.access.project_management_grants import (
    ensure_management_group_unchanged,
    ensure_management_membership_unchanged,
    lock_project_management,
)
from ayon_server.entities import UserEntity
from ayon_server.events import EventStream
from ayon_server.exceptions import ForbiddenException, NotFoundException
from ayon_server.lib.postgres import Postgres

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def project_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Postgres, "fetchrow", AsyncMock(return_value={"skeleton": None})
    )


@pytest.mark.parametrize(
    "global_grant, override, requested, allowed",
    [
        (False, None, False, False),
        (False, None, True, False),
        (True, None, True, False),
        (True, None, False, False),
        (False, None, None, True),
        (True, None, None, True),
        (False, True, True, True),
        (False, True, False, False),
        (True, False, True, False),
        (True, False, False, True),
        (True, False, None, False),
        (False, True, None, False),
        (True, True, None, False),
        (False, False, None, False),
    ],
)
async def test_group_management_changes(
    monkeypatch: pytest.MonkeyPatch,
    global_grant: bool,
    override: bool | None,
    requested: bool | None,
    allowed: bool,
) -> None:
    fetch = AsyncMock(
        side_effect=[
            [{"name": "lead", "data": {"project": {"manage": global_grant}}}],
            []
            if override is None
            else [{"name": "lead", "data": {"project": {"manage": override}}}],
        ]
    )
    monkeypatch.setattr(Postgres, "fetch", fetch)
    permissions = (
        None
        if requested is None
        else Permissions(project=ProjectManagementPermissions(manage=requested))
    )

    if allowed:
        await ensure_management_group_unchanged("project_a", "lead", permissions)
    else:
        with pytest.raises(ForbiddenException, match="Only global managers"):
            await ensure_management_group_unchanged("project_a", "lead", permissions)
    assert fetch.await_count == 2


@pytest.mark.parametrize(
    "previous, new, allowed",
    [
        ([], ["lead"], False),
        (["artist"], ["lead"], False),
        (["lead"], ["artist"], False),
        (["lead"], [], False),
        (["artist"], ["editor"], True),
        (["artist"], [], True),
        (["lead"], ["lead", "editor"], True),
        (["lead", "editor"], ["lead"], True),
        ([], ["masked"], True),
        (["scoped"], [], False),
    ],
)
async def test_membership_management_changes(
    monkeypatch: pytest.MonkeyPatch,
    previous: list[str],
    new: list[str],
    allowed: bool,
) -> None:
    monkeypatch.setattr(
        Postgres,
        "fetch",
        AsyncMock(
            side_effect=[
                [
                    {"name": name, "data": {"project": {"manage": True}}}
                    for name in ("lead", "masked")
                ],
                [
                    {"name": "masked", "data": {"project": {"manage": False}}},
                    {"name": "scoped", "data": {"project": {"manage": True}}},
                ],
            ]
        ),
    )
    if allowed:
        await ensure_management_membership_unchanged("project_a", previous, new)
    else:
        with pytest.raises(ForbiddenException, match="Only global managers"):
            await ensure_management_membership_unchanged("project_a", previous, new)


async def test_lock_order_is_consistent(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = AsyncMock()
    monkeypatch.setattr(Postgres, "advisory_xact_lock", lock)

    await lock_project_management(["project_b", "project_a", "project_b"])

    assert lock.await_args_list == [
        call("project-management:studio", shared=True),
        call("project-management:project:project_a"),
        call("project-management:project:project_b"),
    ]


async def test_global_group_write_takes_exclusive_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = AsyncMock()
    monkeypatch.setattr(Postgres, "advisory_xact_lock", lock)

    await lock_project_management(["_"])

    lock.assert_awaited_once_with("project-management:studio", shared=False)


@pytest.fixture
def grant_endpoints(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield

    async def sessions() -> AsyncIterator[None]:
        return
        yield

    async def fetch(query: str, *args: object) -> list[dict[str, object]]:
        if query == "SELECT name, data FROM public.access_groups":
            return []
        if query == "SELECT name, data FROM project_project_a.access_groups":
            return [
                {"name": "lead", "data": {"project": {"manage": True}}},
                {"name": "artist", "data": {"project": {"manage": False}}},
            ]
        assert "WITH deleted AS" in query
        return [{"name": "lead"}]

    target = UserEntity(
        {"name": "target", "data": {"accessGroups": {"project_a": ["artist"]}}},
        exists=True,
    )
    save = AsyncMock()
    execute = AsyncMock()
    lock = AsyncMock()
    monkeypatch.setattr(Postgres, "advisory_xact_lock", lock)
    monkeypatch.setattr(Postgres, "transaction", transaction)
    monkeypatch.setattr(Postgres, "execute", execute)
    monkeypatch.setattr(Postgres, "fetch", fetch)
    monkeypatch.setattr(UserEntity, "load", AsyncMock(return_value=target))
    monkeypatch.setattr(UserEntity, "save", save)
    monkeypatch.setattr(EventStream, "dispatch", AsyncMock())
    monkeypatch.setattr(users, "get_project_users", AsyncMock(return_value={}))
    monkeypatch.setattr(
        project_access,
        "get_project_list",
        AsyncMock(return_value=[SimpleNamespace(name="project_a")]),
    )
    monkeypatch.setattr(project_access.Session, "list", sessions)
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {
            ("delegate", "_"): Permissions(
                project=ProjectManagementPermissions(access=2)
            )
        },
    )
    return SimpleNamespace(target=target, save=save, execute=execute, lock=lock)


@pytest.mark.parametrize("endpoint", ["group_save", "group_delete", "single", "bulk"])
@pytest.mark.parametrize("global_manager", [False, True])
async def test_grant_endpoints_require_global_manager(
    grant_endpoints: SimpleNamespace, endpoint: str, global_manager: bool
) -> None:
    actor = UserEntity(
        {
            "name": "delegate",
            "data": {
                "isManager": global_manager,
                "accessGroups": {"project_a": ["delegate"]},
            },
        },
        exists=True,
    )

    async def request() -> None:
        if endpoint == "group_save":
            await access_groups.save_access_group(
                actor,
                "artist",
                "project_a",
                Permissions(project=ProjectManagementPermissions(manage=True)),
            )
        elif endpoint == "group_delete":
            await access_groups.delete_access_group(
                actor, "lead", "project_a", BackgroundTasks()
            )
        elif endpoint == "single":
            await users.update_project_user(actor, "project_a", "target", ["lead"])
        else:
            await project_access.set_projects_access(
                actor, {"target": {"project_a": ["lead"]}}
            )

    if global_manager:
        await request()
    else:
        with pytest.raises(ForbiddenException, match="Only global managers"):
            await request()
        grant_endpoints.save.assert_not_awaited()
        assert not any(
            "INSERT" in call.args[0] for call in grant_endpoints.execute.await_args_list
        )
    if endpoint in ("group_save", "group_delete"):
        assert grant_endpoints.lock.await_args_list == [
            call("project-management:studio", shared=True),
            call("project-management:project:project_a"),
        ]


@pytest.mark.parametrize("endpoint", ["single", "bulk"])
async def test_delegated_ordinary_membership_still_works(
    grant_endpoints: SimpleNamespace, endpoint: str
) -> None:
    actor = UserEntity(
        {
            "name": "delegate",
            "data": {"accessGroups": {"project_a": ["delegate"]}},
        },
        exists=True,
    )
    if endpoint == "single":
        await users.update_project_user(actor, "project_a", "target", ["editor"])
    else:
        await project_access.set_projects_access(
            actor, {"target": {"project_a": ["editor"]}}
        )

    assert grant_endpoints.target.data["accessGroups"]["project_a"] == ["editor"]
    grant_endpoints.save.assert_awaited_once()


@pytest.mark.parametrize("endpoint", ["single", "bulk"])
@pytest.mark.parametrize(
    "previous, new, allowed",
    [
        (["artist"], ["editor"], True),
        (["artist"], ["lead"], False),
        (["lead"], ["artist"], False),
        (["lead"], ["lead", "artist"], True),
    ],
)
async def test_skeleton_membership_uses_global_grants(
    grant_endpoints: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    previous: list[str],
    new: list[str],
    allowed: bool,
) -> None:
    metadata = AsyncMock(return_value={"skeleton": "true"})
    fetch = AsyncMock(
        return_value=[
            {"name": "lead", "data": {"project": {"manage": True}}},
            {"name": "artist", "data": {}},
            {"name": "editor", "data": {}},
        ]
    )
    monkeypatch.setattr(Postgres, "fetchrow", metadata)
    monkeypatch.setattr(Postgres, "fetch", fetch)
    grant_endpoints.target.data["accessGroups"]["project_a"] = previous.copy()
    actor = UserEntity(
        {"name": "delegate", "data": {"accessGroups": {"project_a": ["delegate"]}}},
        exists=True,
    )

    async def request() -> None:
        if endpoint == "single":
            await users.update_project_user(actor, "project_a", "target", new)
        else:
            await project_access.set_projects_access(
                actor, {"target": {"project_a": new}}
            )

    if allowed:
        await request()
        grant_endpoints.save.assert_awaited_once()
        assert grant_endpoints.target.data["accessGroups"]["project_a"] == new
    else:
        with pytest.raises(ForbiddenException, match="Only global managers"):
            await request()
        grant_endpoints.save.assert_not_awaited()
        assert grant_endpoints.target.data["accessGroups"]["project_a"] == previous
    metadata.assert_awaited_once()
    fetch.assert_awaited_once_with("SELECT name, data FROM public.access_groups")


async def test_missing_project_does_not_inherit_global_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Postgres, "fetchrow", AsyncMock(return_value=None))
    fetch = AsyncMock()
    monkeypatch.setattr(Postgres, "fetch", fetch)

    with pytest.raises(NotFoundException, match="Project missing not found"):
        await ensure_management_membership_unchanged("missing", [], ["artist"])
    fetch.assert_not_awaited()


async def test_bulk_validates_all_users_before_saving(
    grant_endpoints: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead = UserEntity(
        {"name": "zlead", "data": {"accessGroups": {"project_a": ["lead"]}}},
        exists=True,
    )
    monkeypatch.setattr(
        UserEntity,
        "load",
        AsyncMock(side_effect=[grant_endpoints.target, lead]),
    )
    actor = UserEntity(
        {"name": "delegate", "data": {"accessGroups": {"project_a": ["delegate"]}}},
        exists=True,
    )

    with pytest.raises(ForbiddenException, match="Only global managers"):
        await project_access.set_projects_access(
            actor,
            {
                "target": {"project_a": ["editor"]},
                "zlead": {"project_a": []},
            },
        )

    grant_endpoints.save.assert_not_awaited()
    assert grant_endpoints.target.data["accessGroups"]["project_a"] == ["artist"]


async def test_delegated_ordinary_group_edit_still_works(
    grant_endpoints: SimpleNamespace,
) -> None:
    actor = UserEntity(
        {"name": "delegate", "data": {"accessGroups": {"project_a": ["delegate"]}}},
        exists=True,
    )
    await access_groups.save_access_group(
        actor,
        "artist",
        "project_a",
        Permissions(project=ProjectManagementPermissions(anatomy=2)),
    )

    assert any(
        "INSERT" in call.args[0] for call in grant_endpoints.execute.await_args_list
    )


async def test_management_alone_does_not_allow_access_administration(
    grant_endpoints: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        AccessGroups,
        "access_groups",
        {("lead", "_"): Permissions(project=ProjectManagementPermissions(manage=True))},
    )
    actor = UserEntity(
        {"name": "lead", "data": {"accessGroups": {"project_a": ["lead"]}}},
        exists=True,
    )

    with pytest.raises(ForbiddenException, match="access"):
        await users.update_project_user(actor, "project_a", "target", ["editor"])

    grant_endpoints.execute.assert_not_awaited()
    grant_endpoints.save.assert_not_awaited()

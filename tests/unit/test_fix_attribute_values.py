"""Fixing the stored attribute values of all projects (fix_attribute_values)."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from asyncpg.exceptions import InvalidSchemaNameError, UndefinedTableError

from ayon_server.attributes import fix_attribute_values as module
from ayon_server.lib.postgres import Postgres


def fix_all(monkeypatch, *, fail: Exception, existing: set[str]) -> list[str]:
    """Run the sweep over projects `deleted` and `kept`, return rebuilt projects.

    The schema of `deleted` is dropped after the project list is read, unless
    `project_deleted` is in `existing` (schema names): fixing its folders raises
    UndefinedTableError, rebuilding its hierarchy InvalidSchemaNameError.
    `kept` has one invalid value.
    """
    rebuilt: list[str] = []

    async def get_project_list() -> list[Any]:
        return [SimpleNamespace(name="deleted"), SimpleNamespace(name="kept")]

    async def fix_table(table: str, *args: Any, **kwargs: Any) -> int:
        if table == "project_deleted.folders" and isinstance(fail, UndefinedTableError):
            raise fail
        return 1 if table == "project_kept.folders" else 0

    async def rebuild(project_name: str) -> None:
        if project_name == "deleted" and isinstance(fail, InvalidSchemaNameError):
            raise fail
        rebuilt.append(project_name)

    async def fetchrow(query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        assert "to_regnamespace" in query
        return {"exists": args[0] in existing}

    monkeypatch.setattr(module, "get_project_list", get_project_list)
    monkeypatch.setattr(module, "fix_table", fix_table)
    monkeypatch.setattr(module, "rebuild_inherited_attributes", rebuild)
    monkeypatch.setattr(module, "rebuild_hierarchy_cache", rebuild)
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)

    assert asyncio.run(module.fix_attribute_values(attribute_names=["fps"])) == 1
    return rebuilt


@pytest.mark.parametrize(
    "error",
    [UndefinedTableError("gone"), InvalidSchemaNameError("gone")],
    ids=["fix_table", "rebuild"],
)
def test_project_deleted_during_the_sweep_is_skipped(monkeypatch, error):
    rebuilt = fix_all(monkeypatch, fail=error, existing={"project_kept"})
    assert rebuilt == ["kept", "kept"]


def test_missing_table_of_existing_project_fails(monkeypatch):
    with pytest.raises(UndefinedTableError):
        fix_all(
            monkeypatch,
            fail=UndefinedTableError("missing"),
            existing={"project_deleted", "project_kept"},
        )

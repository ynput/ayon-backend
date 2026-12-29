"""Marking search rows outdated in all projects (mark_attributes_outdated)."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from asyncpg.exceptions import UndefinedTableError

from ayon_server.entity_search import indexer
from ayon_server.helpers import project_list
from ayon_server.lib.postgres import Postgres


def mark_all(monkeypatch, *, existing: set[str]) -> list[str]:
    """Run the sweep over projects `deleted` and `kept`, return updated schemas.

    The tables of `deleted` are missing (UndefinedTableError). Its schema was
    dropped after the project list was read, unless `project_deleted` is in
    `existing` (schema names).
    """
    updated: list[str] = []

    async def get_project_list() -> list[Any]:
        return [SimpleNamespace(name="deleted"), SimpleNamespace(name="kept")]

    async def execute(query: str, *args: Any, **kwargs: Any) -> None:
        if "project_deleted." in query:
            raise UndefinedTableError("gone")
        updated.append(query.split()[1].split(".")[0])

    async def fetchrow(query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        assert "to_regnamespace" in query
        return {"exists": args[0] in existing}

    # `code` became searchable
    monkeypatch.setattr(indexer, "indexed_attributes", lambda: {"folder": ["code"]})
    monkeypatch.setattr(project_list, "get_project_list", get_project_list)
    monkeypatch.setattr(Postgres, "execute", execute)
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)

    asyncio.run(indexer.mark_attributes_outdated({"folder": []}))
    return updated


def test_project_deleted_during_the_sweep_is_skipped(monkeypatch):
    assert mark_all(monkeypatch, existing={"project_kept"}) == ["project_kept"]


def test_missing_table_of_existing_project_fails(monkeypatch):
    with pytest.raises(UndefinedTableError):
        mark_all(monkeypatch, existing={"project_deleted", "project_kept"})

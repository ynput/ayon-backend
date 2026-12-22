"""Keeping the entity_search rows up to date (the sweep and invalidations).

Everything runs in a project schema created in a transaction,
which is rolled back at the end. `now()` is constant in a transaction,
so changed rows get a later `updated_at` explicitly.
"""

from types import SimpleNamespace

from ayon_server.helpers.hierarchy_cache import AYON_INTERNAL_FOLDER_NAME
from ayon_server.lib.postgres import Postgres
from ayon_server.utils import create_uuid

PROJECT = "test_entity_search"


class Rollback(Exception):
    pass


def _rolled_back(run, coro) -> None:
    try:
        run(coro)
    except Rollback:
        return
    raise AssertionError("The test did not finish")


async def _create_project() -> dict[str, str]:
    """Create sh010 with a task, a product and versions 1 and 1000."""
    await Postgres.execute(f"CREATE SCHEMA project_{PROJECT}")
    await Postgres.execute(f"SET LOCAL search_path TO project_{PROJECT}")
    with open("schemas/schema.project.sql") as f:
        await Postgres.execute(f.read())
    await Postgres.set_project_schema(PROJECT)
    await Postgres.execute("INSERT INTO folder_types (name) VALUES ('Shot')")
    await Postgres.execute("INSERT INTO task_types (name) VALUES ('Lighting')")
    await Postgres.execute("INSERT INTO statuses (name) VALUES ('Todo')")

    ids = {name: create_uuid() for name in ("sh010", "task", "product", "v1", "v1000")}
    await Postgres.execute(
        "INSERT INTO folders (id, name, folder_type, status)"
        " VALUES ($1, 'sh010', 'Shot', 'Todo')",
        ids["sh010"],
    )
    await Postgres.execute(
        "INSERT INTO tasks (id, name, folder_id, task_type, status)"
        " VALUES ($1, 'light', $2, 'Lighting', 'Todo')",
        ids["task"],
        ids["sh010"],
    )
    await Postgres.execute(
        "INSERT INTO products (id, name, folder_id, product_type, status)"
        " VALUES ($1, 'renderMain', $2, 'render', 'Todo')",
        ids["product"],
        ids["sh010"],
    )
    for key, version in (("v1", 1), ("v1000", 1000)):
        await Postgres.execute(
            "INSERT INTO versions (id, version, product_id, status)"
            " VALUES ($1, $2, $3, 'Todo')",
            ids[key],
            version,
            ids["product"],
        )
    await Postgres.execute("REFRESH MATERIALIZED VIEW hierarchy")
    return ids


async def _literals(entity_id: str) -> str | None:
    row = await Postgres.fetchrow(
        "SELECT literals, updated_at FROM entity_search WHERE entity_id = $1",
        entity_id,
    )
    return row["literals"] if row["updated_at"] else None  # None: outdated


async def _sweep_follows_changes(monkeypatch) -> None:
    from ayon_server.entities.project_aux_tables import aux_table_update
    from ayon_server.entity_search import backfill, mark_attributes_outdated
    from ayon_server.entity_search.indexer import indexed_attributes
    from ayon_server.helpers import project_list

    async with Postgres.transaction():
        ids = await _create_project()
        counts = await backfill(PROJECT)
        assert counts == {
            "folder": 1,
            "task": 1,
            "product": 1,
            "version": 2,
            "comment": 0,
        }
        # Version numbers are padded to three digits, never truncated
        assert await _literals(ids["v1"]) == "rendermain v001"
        assert await _literals(ids["v1000"]) == "rendermain v1000"

        # A product renamed without the indexer queue: the sweep takes
        # its versions along (they did not change themselves)
        await Postgres.execute(
            "UPDATE products SET name = 'renderFinal',"
            " updated_at = updated_at + interval '1 second' WHERE id = $1",
            ids["product"],
        )
        await backfill(PROJECT)
        assert await _literals(ids["v1"]) == "renderfinal v001"

        # Task types are renamed by a cascade, without updated_at
        await aux_table_update(
            PROJECT,
            "task_types",
            [{"name": "Relighting", "original_name": "Lighting"}],
        )
        assert await _literals(ids["task"]) is None
        await backfill(PROJECT)
        assert await _literals(ids["task"]) == "light relighting"

        # An attribute which stops being searchable marks only the entities
        # with its value (one becoming searchable works the same way)
        monkeypatch.setattr(
            project_list,
            "get_project_list",
            _async_value([SimpleNamespace(name=PROJECT)]),
        )
        before = indexed_attributes()
        before["folder"] = [*before["folder"], "removedAttribute"]
        await mark_attributes_outdated(before)
        assert await _literals(ids["sh010"]) is not None  # has no value
        await Postgres.execute(
            'UPDATE folders SET attrib = \'{"removedAttribute": "x"}\','
            " updated_at = updated_at + interval '1 second' WHERE id = $1",
            ids["sh010"],
        )
        await backfill(PROJECT)
        await mark_attributes_outdated(before)
        assert await _literals(ids["sh010"]) is None
        assert await _literals(ids["task"]) is not None
        assert (await backfill(PROJECT))["folder"] == 1

        raise Rollback()


async def _repaired_values_are_reindexed() -> None:
    from ayon_server.attributes.fix_attribute_values import fix_table
    from ayon_server.entities.core.attrib import attribute_library
    from ayon_server.entity_search import backfill, indexed_attributes

    # A free-text attribute without constraints: True is converted, not removed
    names = [
        attr["name"]
        for attr in attribute_library["folder"]
        if attr["name"] in indexed_attributes()["folder"]
        and not {"regex", "min_length", "max_length"} & attr.keys()
    ]
    if not names:
        raise Rollback()  # nothing to test with
    async with Postgres.transaction():
        ids = await _create_project()
        await Postgres.execute(
            "UPDATE folders SET attrib = $1 WHERE id = $2",
            {names[0]: True},  # not a string: converted to "True"
            ids["sh010"],
        )
        await backfill(PROJECT)
        assert await fix_table(f"project_{PROJECT}.folders", "id", "folder") == 1
        assert await _literals(ids["sh010"]) is None
        await backfill(PROJECT)
        row = await Postgres.fetchrow(
            "SELECT attributes FROM entity_search WHERE entity_id = $1", ids["sh010"]
        )
        assert row["attributes"] == "true"
        raise Rollback()


async def _backfill_pending() -> None:
    from ayon_server.entity_search.indexer import BACKFILL_FLAG, backfill_pending

    async with Postgres.transaction():
        await _create_project()
        # The migration creating the table flags the project
        await Postgres.execute(
            "INSERT INTO public.projects (name, code) VALUES ($1, 'tes')", PROJECT
        )
        await Postgres.execute("DROP TABLE entity_search")
        with open("schemas/migrations/00000017.sql") as f:
            await Postgres.execute(f.read())
        await Postgres.set_project_schema(PROJECT)
        row = await Postgres.fetchrow(
            "SELECT data FROM public.projects WHERE name = $1", PROJECT
        )
        assert row["data"] == {BACKFILL_FLAG: True}

        key = f"entity-search:backfill:{PROJECT}"
        lock = "SELECT pg_advisory_lock(hashtextextended($1, 0))"
        unlock = "SELECT pg_advisory_unlock(hashtextextended($1, 0))"
        # Another process (replica) holds the lock: skipped. A connection
        # without context: acquire() would make backfill_pending reuse it
        other = await Postgres._pool_acquire()
        try:
            await other.execute(lock, key)
            assert await backfill_pending(PROJECT) is None
        finally:
            await other.execute(unlock, key)
            await Postgres.pool.release(other)  # type: ignore[union-attr]
        assert (await backfill_pending(PROJECT) or {}).get("version") == 2
        assert await backfill_pending(PROJECT) is None  # the flag is cleared
        raise Rollback()


def _async_value(value):
    async def get(*args, **kwargs):
        return value

    return get


def test_sweep_follows_changes(run, monkeypatch) -> None:
    _rolled_back(run, _sweep_follows_changes(monkeypatch))


def test_backfill_pending(run) -> None:
    _rolled_back(run, _backfill_pending())


def test_repaired_values_are_reindexed(run) -> None:
    _rolled_back(run, _repaired_values_are_reindexed())


async def _hits(text: str, **kwargs) -> list[str]:
    from ayon_server.entity_search.search import _build_search_cte

    cte = await _build_search_cte(PROJECT, text, limit=None, **kwargs)
    assert cte
    return [row["entity_type"] for row in await Postgres.fetch(cte)]


async def _hidden_matches() -> None:
    from ayon_server.entities.core.attrib import attribute_library
    from ayon_server.entity_search import backfill, indexed_attributes

    names = indexed_attributes()["folder"]
    async with Postgres.transaction():
        ids = await _create_project()
        attrib = {"description": "hushword"}
        if names:
            attrib[names[0]] = "zebracode"
        await Postgres.execute(
            "UPDATE folders SET attrib = $1 WHERE id = $2", attrib, ids["sh010"]
        )
        await backfill(PROJECT)

        # Unreadable descriptions and attributes do not match
        assert await _hits("hushword") == ["folder"]
        assert await _hits("hushword", readable_attributes=[]) == []
        assert await _hits("hushword", readable_attributes=["description"]) == [
            "folder"
        ]
        if names:
            readable = [attr["name"] for attr in attribute_library["folder"]]
            assert await _hits("zebracode") == ["folder"]
            assert await _hits("zebracode", readable_attributes=["description"]) == []
            assert await _hits("zebracode", readable_attributes=readable) == ["folder"]

        # Rows moved under the internal folder do not match, the sweep removes them
        internal = create_uuid()
        await Postgres.execute(
            "INSERT INTO folders (id, name, folder_type, status)"
            " VALUES ($1, $2, 'Shot', 'Todo')",
            internal,
            AYON_INTERNAL_FOLDER_NAME,
        )
        await Postgres.execute(
            "UPDATE folders SET parent_id = $1 WHERE id = $2", internal, ids["sh010"]
        )
        await Postgres.execute("REFRESH MATERIALIZED VIEW hierarchy")
        assert await _hits("light, renderMain, hushword") == []
        await backfill(PROJECT)
        assert await Postgres.fetchrow("SELECT 1 FROM entity_search") is None
        raise Rollback()


def test_hidden_matches(run) -> None:
    _rolled_back(run, _hidden_matches())


def test_dynamic_enums_are_not_free_text(run, monkeypatch) -> None:
    from ayon_server.entities.core.attrib import attribute_library
    from ayon_server.entity_search import indexed_attributes

    monkeypatch.setitem(
        attribute_library.data,
        "folder",
        [
            {"name": "code", "type": "string"},
            {"name": "status", "type": "string", "enum_resolver": "statuses"},
            {"name": "kind", "type": "string", "enum": [{"value": "a"}]},
            {"name": "description", "type": "string"},
        ],
    )
    assert indexed_attributes()["folder"] == ["code"]


def _restricted_user(folder_paths: list[str]) -> SimpleNamespace:
    """A user who reads only these folders (quoted, as folder_access_list
    returns them), all attributes, sibling tasks and uncategorized comments."""
    perms = SimpleNamespace(
        attrib_read=SimpleNamespace(enabled=False),
        advanced=SimpleNamespace(show_sibling_tasks=True),
    )
    return SimpleNamespace(
        name="restricted",
        is_manager=False,
        is_guest=False,
        path_access_cache={PROJECT: {"read": folder_paths}},
        permissions=lambda project_name: perms,
    )


async def _search_applies_user_access() -> None:
    from ayon_server.entity_search import backfill
    from ayon_server.entity_search.search import search

    async with Postgres.transaction():
        await _create_project()
        await backfill(PROJECT)

        async def found(user) -> list[str]:
            rows = await search(user, PROJECT, "sh010", entity_types=["folder"])
            return [row["folder_path"] for row in rows]

        assert await found(None) == ["sh010"]
        assert await found(_restricted_user(['"sh010"', '"sh010/%"'])) == ["sh010"]
        assert await found(_restricted_user(['"sh020"', '"sh020/%"'])) == []
        raise Rollback()


def test_search_applies_user_access(run) -> None:
    _rolled_back(run, _search_applies_user_access())


async def _reviewables_only_filters_before_the_limit() -> None:
    from ayon_server.entity_search import backfill
    from ayon_server.entity_search.search import search

    async with Postgres.transaction():
        ids = await _create_project()
        await backfill(PROJECT)

        # v001 ranks above v1000 (shorter literals), only v1000 has a reviewable
        activity_id = create_uuid()
        await Postgres.execute(
            "INSERT INTO activities (id, activity_type, body)"
            " VALUES ($1, 'reviewable', '')",
            activity_id,
        )
        await Postgres.execute(
            "INSERT INTO activity_references"
            " (id, activity_id, reference_type, entity_type, entity_id)"
            " VALUES ($1, $2, 'origin', 'version', $3)",
            create_uuid(),
            activity_id,
            ids["v1000"],
        )

        async def top(**kwargs) -> tuple[str, bool]:
            rows = await search(
                None, PROJECT, "rendermain", entity_types=["version"], limit=1, **kwargs
            )
            assert len(rows) == 1
            return rows[0]["entity_id"], rows[0]["has_reviewables"]

        assert await top() == (ids["v1"], False)
        assert await top(reviewables_only=True) == (ids["v1000"], True)
        raise Rollback()


def test_reviewables_only_filters_before_the_limit(run) -> None:
    _rolled_back(run, _reviewables_only_filters_before_the_limit())

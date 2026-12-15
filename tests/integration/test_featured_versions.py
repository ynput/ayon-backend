"""The featured version joins of versions and entity list items, in Postgres.

Everything runs in a project schema created in a transaction,
which is rolled back at the end.
"""

from collections.abc import Callable
from typing import Any

import pytest

from ayon_server.lib.postgres import Postgres

PROJECT = "test_featured_versions"

# product, version, status. Creation order follows the list order.
VERSIONS = [
    # p1: v3 is the latest, v2 the latest done, a hero points to v1
    ("p1", 1, "Approved"),
    ("p1", 2, "Approved"),
    ("p1", 3, "In progress"),
    ("p1", -1, "Approved"),
    # p2: nothing is done and there is no hero
    ("p2", 1, "In progress"),
    ("p2", 2, "In progress"),
    # p3: created out of order, "latest" is the highest version number (v3),
    # not the newest one (v1)
    ("p3", 3, "Approved"),
    ("p3", 2, "In progress"),
    ("p3", 1, "Approved"),
]

# Inactive versions (product, version). They are featured like the others,
# unless a candidate condition limits the candidates by the active state:
# p1: latest v3 and v1 (the hero points to it) are inactive
# p2: latest v2 is inactive
# p3: latest v3 (also the latest done) is inactive
INACTIVE = {("p1", 1), ("p1", 3), ("p2", 2), ("p3", 3)}

STATUSES = {"Approved": "done", "In progress": "in_progress"}


class Rollback(Exception):
    pass


def _uuid(name: str) -> str:
    return name.encode().hex().ljust(32, "0")


def _hex(value: Any) -> str | None:
    # asyncpg returns UUID objects, the AYON codec may return strings
    return str(value).replace("-", "") if value is not None else None


async def _create_project() -> None:
    await Postgres.execute(f"CREATE SCHEMA project_{PROJECT}")
    await Postgres.execute(f"SET LOCAL search_path TO project_{PROJECT}")
    with open("schemas/schema.project.sql") as f:
        await Postgres.execute(f.read())
    await Postgres.set_project_schema(PROJECT)
    await Postgres.execute("INSERT INTO folder_types (name) VALUES ('Folder')")
    for name, state in STATUSES.items():
        await Postgres.execute(
            "INSERT INTO statuses (name, data) VALUES ($1, $2)", name, {"state": state}
        )
    await Postgres.execute(
        """
        INSERT INTO folders (id, name, folder_type, status)
        VALUES ($1, 'shot', 'Folder', 'Approved')
        """,
        _uuid("folder"),
    )
    for product in ("p1", "p2", "p3"):
        await Postgres.execute(
            """
            INSERT INTO products (id, name, folder_id, product_type, status)
            VALUES ($1, $2, $3, 'render', 'Approved')
            """,
            _uuid(product),
            product,
            _uuid("folder"),
        )
    for product, version, status in VERSIONS:
        await Postgres.execute(
            """
            INSERT INTO versions (id, product_id, version, status, active)
            VALUES ($1, $2, $3, $4, $5)
            """,
            _uuid(f"{product}v{version}"),
            _uuid(product),
            version,
            status,
            (product, version) not in INACTIVE,
        )


def _condition(template: str | None) -> Callable[[str], str] | None:
    if template is None:
        return None
    return lambda alias: template.format(c=alias)


async def _featured(
    flags: list[str], candidate_condition: str | None = None
) -> dict[str | None, str | None]:
    """Featured version of each product.

    `candidate_condition` is a condition on the candidate versions,
    with `{c}` in place of their alias.
    """
    from ayon_server.graphql.resolvers.featured_versions import (
        done_statuses_cte,
        featured_version_id,
        featured_version_joins,
    )

    result: dict[str | None, str | None] = {}
    try:
        async with Postgres.transaction():
            await _create_project()
            aliases, featured_id = featured_version_id(flags)
            joins = featured_version_joins(
                PROJECT, "e", _condition(candidate_condition)
            )
            rows = await Postgres.fetch(
                f"""
                WITH {done_statuses_cte(PROJECT)}
                SELECT DISTINCT e.product_id, {featured_id} AS featured
                FROM project_{PROJECT}.versions e
                {" ".join(joins[alias] for alias in dict.fromkeys(aliases))}
                """
            )
            result = {_hex(r["product_id"]): _hex(r["featured"]) for r in rows}
            raise Rollback()
    except Rollback:
        pass
    return result


def _id(product: str, version: int | None) -> str | None:
    if version is None:
        return None
    return _uuid(f"{product}v{version}")


@pytest.mark.parametrize(
    "flags, p1, p2, p3",
    [
        (["latest"], 3, 2, 3),
        (["latestDone"], 2, None, 3),
        (["hero"], 1, None, None),
        (["latestDone", "latest"], 2, 2, 3),
        (["hero", "latestDone", "latest"], 1, 2, 3),
        (["latest", "hero"], 3, 2, 3),
    ],
)
def test_featured_version_per_product(run, flags, p1, p2, p3):
    assert run(_featured(flags)) == {
        _uuid("p1"): _id("p1", p1),
        _uuid("p2"): _id("p2", p2),
        _uuid("p3"): _id("p3", p3),
    }


@pytest.mark.parametrize(
    "flags, p1, p2, p3",
    [
        (["latest"], 2, 1, 2),
        (["latestDone"], 2, None, 1),
        # The hero points to the inactive v1
        (["hero"], None, None, None),
        (["latestDone", "latest"], 2, 1, 1),
        (["hero", "latestDone", "latest"], 2, 1, 1),
        (["latest", "hero"], 2, 1, 2),
    ],
)
def test_featured_active_version_per_product(run, flags, p1, p2, p3):
    assert run(_featured(flags, "{c}.active")) == {
        _uuid("p1"): _id("p1", p1),
        _uuid("p2"): _id("p2", p2),
        _uuid("p3"): _id("p3", p3),
    }


@pytest.mark.parametrize(
    "flags, p1, p2, p3",
    [
        (["latest"], 3, 2, 3),
        (["latestDone"], 1, None, 3),
        (["hero"], 1, None, None),
    ],
)
def test_featured_inactive_version_per_product(run, flags, p1, p2, p3):
    assert run(_featured(flags, "NOT {c}.active")) == {
        _uuid("p1"): _id("p1", p1),
        _uuid("p2"): _id("p2", p2),
        _uuid("p3"): _id("p3", p3),
    }

"""Featured version of a product: hero, latest done or latest.

Shared by `featuredOnly` of the versions query and of entity list items, so
both pick the same version. Each candidate is a LATERAL join on the product
of a versions row: a scalar subquery in WHERE is several times slower on
large projects when sorting.
"""

from ayon_server.exceptions import BadRequestException

# featuredOnly flag -> alias of its join
FEATURED_JOINS = {"hero": "hp", "latestDone": "ldv", "latest": "lv"}


def done_statuses_cte(project_name: str) -> str:
    """CTE with the names of the statuses in the done state (used by ldv)."""
    return f"""
        done_statuses AS MATERIALIZED (
            SELECT name from project_{project_name}.statuses
            WHERE data->>'state' = 'done'
        )
        """


def featured_version_joins(project_name: str, version_alias: str) -> dict[str, str]:
    """LATERAL joins with the candidate versions of the row's product.

    `version_alias` names the versions row of the query. ldv needs
    the `done_statuses_cte`.
    """
    schema = f"project_{project_name}"
    product_id = f"{version_alias}.product_id"
    return {
        "lv": f"""
            LEFT JOIN LATERAL (
                SELECT id
                FROM {schema}.versions lv_inner
                WHERE lv_inner.product_id = {product_id}
                AND lv_inner.version >= 0
                ORDER BY lv_inner.version DESC
                LIMIT 1
            ) lv ON true
            """,
        "ldv": f"""
            LEFT JOIN LATERAL (
                SELECT v.id
                FROM {schema}.versions v
                WHERE v.product_id = {product_id}
                AND v.version >= 0
                AND v.status IN (SELECT name FROM done_statuses)
                ORDER BY v.version DESC
                LIMIT 1
            ) ldv ON true
            """,
        # The version the product's hero points to, on every row
        # of the product (not only on that version's row). Inactive
        # versions can share its number: the newest one wins, as in
        # the products resolver.
        "hp": f"""
            LEFT JOIN LATERAL (
                SELECT v.id
                FROM {schema}.versions AS h
                INNER JOIN {schema}.versions AS v
                ON v.product_id = h.product_id
                AND v.version = ABS(h.version)
                WHERE h.product_id = {product_id}
                AND h.version < 0
                ORDER BY v.creation_order DESC
                LIMIT 1
            ) hp ON true
            """,
    }


def featured_version_id(flags: list[str]) -> tuple[list[str], str]:
    """Return the joins needed and the id of the featured version.

    The flags are tried in the given order, the first candidate that
    exists wins. The id is NULL when there is none.
    """
    if not flags:
        raise BadRequestException("featuredOnly needs at least one value")
    aliases = []
    for flag in flags:
        if flag not in FEATURED_JOINS:
            raise BadRequestException(
                f"Invalid featuredOnly value: '{flag}'. "
                f"Must be one of {', '.join(repr(f) for f in FEATURED_JOINS)}."
            )
        aliases.append(FEATURED_JOINS[flag])
    return aliases, f"COALESCE({', '.join(f'{a}.id' for a in aliases)})"

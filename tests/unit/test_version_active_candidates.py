"""Active state the latest / latest done / hero candidates are limited to.

Running the queries is tested in tests/api/test_latest_versions.py
"""

from typing import Any

import pytest

from ayon_server.graphql.resolvers.common import EntityVisibility
from ayon_server.graphql.resolvers.versions import active_candidate_condition
from ayon_server.sqlfilter import QueryFilter


def condition(
    visibility: EntityVisibility = EntityVisibility.ALL,
    filter: dict[str, Any] | None = None,
    ids: list[str] | None = None,
) -> str | None:
    """Return the candidate condition for alias 'c', None if there is none."""
    result = active_candidate_condition(
        ids, visibility, QueryFilter(**filter) if filter else None
    )
    return result("c") if result else None


def active(value: Any, operator: str = "eq") -> dict[str, Any]:
    return {"key": "active", "value": value, "operator": operator}


def test_all_versions_have_no_condition():
    assert condition() is None


def test_visible_limits_to_active_versions():
    assert condition(EntityVisibility.VISIBLE) == "c.active"


def test_hidden_includes_versions_of_inactive_products_and_folders():
    assert condition(EntityVisibility.HIDDEN) == (
        "(NOT c.active OR NOT products.active OR NOT folder_ex.active)"
    )


def test_visibility_is_ignored_with_ids():
    # Same as the visibility filter of the query itself
    assert condition(EntityVisibility.VISIBLE, ids=["0" * 32]) is None


@pytest.mark.parametrize(
    "filter, expected",
    [
        ({"conditions": [active(True)]}, "c.active"),
        ({"conditions": [active(False)]}, "NOT c.active"),
        ({"conditions": [active(True, "ne")]}, "NOT c.active"),
        ({"conditions": [active(False, "ne")]}, "c.active"),
        ({"conditions": [active(True, "isnull")]}, "c.active IS NULL"),
        # Other conditions don't change which version is the latest
        (
            {"conditions": [active(True), {"key": "status", "value": "Approved"}]},
            "c.active",
        ),
        # Nested AND groups must be met too
        (
            {"conditions": [{"conditions": [active(True)], "operator": "and"}]},
            "c.active",
        ),
        # A single condition joined by OR must be met
        (
            {"conditions": [active(True)], "operator": "or"},
            "c.active",
        ),
    ],
)
def test_active_condition_of_the_filter(filter, expected):
    assert condition(filter=filter) == expected


@pytest.mark.parametrize(
    "filter",
    [
        {"conditions": [{"key": "status", "value": "Approved"}]},
        # Matching versions don't have to meet a condition joined by OR
        {
            "conditions": [active(True), {"key": "status", "value": "Approved"}],
            "operator": "or",
        },
        {
            "conditions": [
                {"key": "status", "value": "Approved"},
                {
                    "conditions": [active(True), {"key": "version", "value": 1}],
                    "operator": "or",
                },
            ]
        },
    ],
)
def test_filter_without_required_active_condition(filter):
    assert condition(filter=filter) is None


def test_visibility_and_filter_are_combined():
    assert (
        condition(EntityVisibility.VISIBLE, filter={"conditions": [active(True)]})
        == "c.active AND c.active"
    )

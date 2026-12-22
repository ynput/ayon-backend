"""SQL built for the featured version of a product.

Running it in Postgres is tested in tests/integration/test_featured_versions.py
"""

import pytest

from ayon_server.exceptions import BadRequestException
from ayon_server.graphql.resolvers.featured_versions import (
    featured_version_id,
    featured_version_joins,
)


def test_flags_keep_their_priority_order():
    assert featured_version_id(["latest", "hero"]) == (
        ["lv", "hp"],
        "COALESCE(lv.id, hp.id)",
    )
    assert featured_version_id(["hero", "latestDone", "latest"]) == (
        ["hp", "ldv", "lv"],
        "COALESCE(hp.id, ldv.id, lv.id)",
    )


def test_joins_use_the_version_alias():
    for sql in featured_version_joins("demo", "e").values():
        assert "e.product_id" in sql
        assert "versions.product_id" not in sql


def test_candidate_condition_limits_every_candidate():
    joins = featured_version_joins("demo", "e", lambda alias: f"{alias}.active")
    assert "AND lv_inner.active" in joins["lv"]
    assert "AND v.active" in joins["ldv"]
    # The version the hero points to, not the hero version itself
    assert "AND v.active" in joins["hp"]
    assert "h.active" not in joins["hp"]


def test_no_candidate_condition_by_default():
    for sql in featured_version_joins("demo", "e").values():
        assert ".active" not in sql


@pytest.mark.parametrize("flags", [[], ["newest"], ["latest", "heroOnly"]])
def test_invalid_flags_are_rejected(flags):
    with pytest.raises(BadRequestException):
        featured_version_id(flags)

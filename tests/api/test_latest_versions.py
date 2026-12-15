"""latestOnly / featuredOnly / isLatest of versions with inactive versions.

The latest (latest done, hero) version of a product is picked from the
versions with the active state the query asks for, using `visibility`
or an `active` condition in `filter`. Before, the latest version was
picked from all versions and filtered out afterwards, so a product with
an inactive newest version had no latest version at all.
"""

import json
from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import GraphQL, TempProject


def active_filter(active: bool) -> str:
    """`filter` argument with a condition on the active state."""
    query_filter = {"conditions": [{"key": "active", "value": active}]}
    return json.dumps(json.dumps(query_filter))


# Products: version number -> (active, done status), hero versions
# point to the version of their absolute number
PRODUCTS: dict[str, dict[str, Any]] = {
    "allActive": {"versions": {1: (True, False), 2: (True, False)}},
    "newestInactive": {"versions": {1: (True, False), 2: (False, False)}},
    "twoNewestInactive": {
        "versions": {
            1: (True, False),
            2: (True, False),
            3: (False, False),
            4: (False, False),
        }
    },
    "allInactive": {"versions": {1: (False, False), 2: (False, False)}},
    # v2 is the latest done version, but inactive
    "doneInactive": {"versions": {1: (True, True), 2: (False, True), 3: (True, False)}},
    # The hero points to the inactive v2
    "heroInactive": {
        "versions": {1: (True, False), 2: (False, False), -2: (True, False)}
    },
    # Active versions of an inactive product
    "inactiveProduct": {
        "active": False,
        "versions": {1: (True, False), 2: (True, False)},
    },
}


@pytest.fixture(scope="module")
def product_ids(temp_project: TempProject) -> Iterator[dict[str, str]]:
    """Product ids by name."""
    p = temp_project
    statuses = p.api.get(f"/api/projects/{p.name}").json()["statuses"]
    done = next(s["name"] for s in statuses if s.get("state") == "done")
    not_done = next(s["name"] for s in statuses if s.get("state") != "done")

    folder_id = p.create("folder", name="latest", folderType=p.folder_types[0])
    ids = {}
    for name, product in PRODUCTS.items():
        product_id = p.create(
            "product",
            name=name,
            productType="render",
            folderId=folder_id,
            active=product.get("active", True),
        )
        ids[name] = product_id
        for version, (active, is_done) in product["versions"].items():
            p.create(
                "version",
                productId=product_id,
                version=version,
                active=active,
                status=done if is_done else not_done,
            )
    yield ids


def query_versions(
    graphql: GraphQL,
    project_name: str,
    product_ids: dict[str, str],
    arguments: str,
    fields: str = "",
) -> list[dict[str, Any]]:
    """Versions of the products, with the product name as 'product'."""
    names = {product_id: name for name, product_id in product_ids.items()}
    data = graphql(
        f'{{ project(name: "{project_name}") {{ versions('
        f"productIds: {json.dumps(list(product_ids.values()))}, {arguments}) "
        f"{{ edges {{ node {{ productId version {fields} }} }} }} }} }}"
    )
    return [
        {**edge["node"], "product": names[edge["node"]["productId"]]}
        for edge in data["project"]["versions"]["edges"]
    ]


def featured(
    graphql: GraphQL,
    project_name: str,
    product_ids: dict[str, str],
    arguments: str,
) -> dict[str, int]:
    """Version number of the one version returned for each product."""
    result: dict[str, int] = {}
    for version in query_versions(graphql, project_name, product_ids, arguments):
        assert version["product"] not in result, f"More versions: {arguments}"
        result[version["product"]] = version["version"]
    return result


@pytest.mark.parametrize(
    "arguments, expected",
    [
        # Unchanged: the newest version of every product
        (
            "latestOnly: true",
            {
                "allActive": 2,
                "newestInactive": 2,
                "twoNewestInactive": 4,
                "allInactive": 2,
                "doneInactive": 3,
                "heroInactive": 2,
                "inactiveProduct": 2,
            },
        ),
        (
            "latestOnly: true, visibility: VISIBLE",
            {
                "allActive": 2,
                "newestInactive": 1,
                "twoNewestInactive": 2,
                "doneInactive": 3,
                "heroInactive": 1,
            },
        ),
        (
            f"latestOnly: true, filter: {active_filter(True)}",
            {
                "allActive": 2,
                "newestInactive": 1,
                "twoNewestInactive": 2,
                "doneInactive": 3,
                "heroInactive": 1,
                # The filter is on the version, not on its product
                "inactiveProduct": 2,
            },
        ),
        (
            f"latestOnly: true, filter: {active_filter(False)}",
            {
                "newestInactive": 2,
                "twoNewestInactive": 4,
                "allInactive": 2,
                "doneInactive": 2,
                "heroInactive": 2,
            },
        ),
        (
            "latestOnly: true, visibility: HIDDEN",
            {
                "newestInactive": 2,
                "twoNewestInactive": 4,
                "allInactive": 2,
                "doneInactive": 2,
                "heroInactive": 2,
                # Every version of an inactive product is hidden
                "inactiveProduct": 2,
            },
        ),
        (
            'featuredOnly: ["latest"], visibility: VISIBLE',
            {
                "allActive": 2,
                "newestInactive": 1,
                "twoNewestInactive": 2,
                "doneInactive": 3,
                "heroInactive": 1,
            },
        ),
        ('featuredOnly: ["latestDone"]', {"doneInactive": 2}),
        ('featuredOnly: ["latestDone"], visibility: VISIBLE', {"doneInactive": 1}),
        (
            'featuredOnly: ["hero", "latest"]',
            {
                "allActive": 2,
                "newestInactive": 2,
                "twoNewestInactive": 4,
                "allInactive": 2,
                "doneInactive": 3,
                "heroInactive": 2,
                "inactiveProduct": 2,
            },
        ),
        # The hero points to an inactive version: the latest active instead
        (
            'featuredOnly: ["hero", "latest"], visibility: VISIBLE',
            {
                "allActive": 2,
                "newestInactive": 1,
                "twoNewestInactive": 2,
                "doneInactive": 3,
                "heroInactive": 1,
            },
        ),
    ],
)
def test_latest_version_of_the_active_state(
    graphql: GraphQL,
    temp_project: TempProject,
    product_ids: dict[str, str],
    arguments: str,
    expected: dict[str, int],
) -> None:
    assert featured(graphql, temp_project.name, product_ids, arguments) == expected


@pytest.mark.parametrize(
    "arguments, latest, latest_done",
    [
        # All versions: the newest versions, active or not
        (
            "visibility: ALL",
            {"newestInactive": 2, "doneInactive": 3},
            {"doneInactive": 2},
        ),
        (
            "visibility: VISIBLE",
            {"newestInactive": 1, "doneInactive": 3},
            {"doneInactive": 1},
        ),
        (
            f"filter: {active_filter(True)}",
            {"newestInactive": 1, "doneInactive": 3},
            {"doneInactive": 1},
        ),
    ],
)
def test_is_latest_of_the_active_state(
    graphql: GraphQL,
    temp_project: TempProject,
    product_ids: dict[str, str],
    arguments: str,
    latest: dict[str, int],
    latest_done: dict[str, int],
) -> None:
    """Only the latest (done) version of each product is marked as such."""
    products = {name: product_ids[name] for name in ("newestInactive", "doneInactive")}
    versions = query_versions(
        graphql, temp_project.name, products, arguments, "isLatest isLatestDone"
    )
    assert sorted(
        (v["product"], v["version"]) for v in versions if v["isLatest"]
    ) == sorted(latest.items())
    assert sorted(
        (v["product"], v["version"]) for v in versions if v["isLatestDone"]
    ) == sorted(latest_done.items())

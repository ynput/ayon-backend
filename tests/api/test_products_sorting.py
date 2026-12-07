"""Sorting products by the time of their latest version."""

from collections.abc import Iterator

import pytest

from .conftest import GraphQL, TempProject


@pytest.fixture(scope="module")
def products(temp_project: TempProject) -> Iterator[str]:
    """Products whose own order differs from their latest versions.

    Created in order: products a, b, c, then a v2, b v1, a v1. The latest
    version of a is v2 (highest number), although its v1 is newer.
    c has no versions. At last, a v2 is updated.
    """
    p = temp_project
    folder = p.create("folder", name="sh010", folderType=p.folder_types[0])
    ids = {
        name: p.create("product", name=name, productType="render", folderId=folder)
        for name in ("a", "b", "c")
    }
    a_v2 = p.create("version", productId=ids["a"], version=2)
    p.create("version", productId=ids["b"], version=1)
    p.create("version", productId=ids["a"], version=1)
    result = p.op("update", "version", a_v2, data={"status": p.statuses[-1]})
    assert result["success"], result
    yield folder


def _names(graphql: GraphQL, project: str, folder: str, args: str) -> list[str]:
    data = graphql(
        f'{{ project(name: "{project}") {{ products(folderIds: ["{folder}"], {args}) '
        "{ edges { node { name } } } } }"
    )
    return [edge["node"]["name"] for edge in data["project"]["products"]["edges"]]


def _walk(graphql: GraphQL, project: str, folder: str, sort_by: str) -> list[str]:
    """Return the names paging one product at a time."""
    names: list[str] = []
    page_args = f'sortBy: "{sort_by}", first: 1'
    for _ in range(5):
        data = graphql(
            f'{{ project(name: "{project}") {{ products(folderIds: ["{folder}"], '
            f"{page_args}) "
            "{ pageInfo { hasNextPage endCursor } edges { node { name } } } } }"
        )
        products = data["project"]["products"]
        names.extend(edge["node"]["name"] for edge in products["edges"])
        if not products["pageInfo"]["hasNextPage"]:
            return names
        cursor = products["pageInfo"]["endCursor"]
        page_args = f'sortBy: "{sort_by}", first: 1, after: "{cursor}"'
    raise AssertionError(f"Paging did not end: {names}")


@pytest.mark.parametrize(
    "sort_by, expected",
    [
        ("createdAt", ["a", "b", "c"]),
        ("latestVersionCreatedAt", ["c", "a", "b"]),
        ("-latestVersionCreatedAt", ["b", "a", "c"]),
        ("latestVersionUpdatedAt", ["c", "b", "a"]),
    ],
)
def test_sort_products_by_latest_version(
    graphql: GraphQL,
    temp_project: TempProject,
    products: str,
    sort_by: str,
    expected: list[str],
) -> None:
    name = temp_project.name
    assert _names(graphql, name, products, f'sortBy: "{sort_by}"') == expected
    assert _walk(graphql, name, products, sort_by) == expected

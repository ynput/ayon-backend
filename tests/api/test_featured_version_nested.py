"""Featured version of a product that is not loaded by the products query.

`product.featuredVersion` must give the same version when the product
is reached through a version, as it does under `products`.
"""

from typing import Any

import httpx
import pytest

from .conftest import GraphQL, TempProject, create_temp_project


@pytest.fixture(scope="module")
def product(temp_project: TempProject) -> dict[str, Any]:
    """A product with a done v001, a newer v002 and a hero of v001."""
    project = temp_project
    response = project.api.get(f"/api/projects/{project.name}")
    statuses = response.json()["statuses"]
    done = next(s["name"] for s in statuses if s.get("state") == "done")
    not_done = next(s["name"] for s in statuses if s.get("state") != "done")

    folder_id = project.create(
        "folder", name="featured", folderType=project.folder_types[0]
    )
    product_id = project.create(
        "product", name="render", folderId=folder_id, productType="render"
    )
    ids = {
        "v001": project.create("version", version=1, productId=product_id, status=done),
        "v002": project.create(
            "version", version=2, productId=product_id, status=not_done
        ),
    }
    project.create("version", version=-1, productId=product_id)
    return {"id": product_id, "versions": ids}


@pytest.fixture(scope="module")
def wip_product(temp_project: TempProject) -> dict[str, Any]:
    """A product with only a v001 that is not done and no hero."""
    project = temp_project
    response = project.api.get(f"/api/projects/{project.name}")
    statuses = response.json()["statuses"]
    not_done = next(s["name"] for s in statuses if s.get("state") != "done")

    folder_id = project.create("folder", name="wip", folderType=project.folder_types[0])
    product_id = project.create(
        "product", name="plate", folderId=folder_id, productType="plate"
    )
    version_id = project.create(
        "version", version=1, productId=product_id, status=not_done
    )
    return {"id": product_id, "versions": {"v001": version_id}}


def featured_versions(
    graphql: GraphQL, project_name: str, product: dict[str, Any], order: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any] | None]]:
    """Return featuredVersion from `product` and from products of its versions."""
    featured = f"featuredVersion{order} {{ id featuredVersionType }}"
    version_id = next(iter(product["versions"].values()))
    data = graphql(
        f"""
        {{
            project(name: "{project_name}") {{
                product(id: "{product["id"]}") {{ {featured} }}
                versions(productIds: ["{product["id"]}"]) {{
                    edges {{ node {{ product {{ {featured} }} }} }}
                }}
                version(id: "{version_id}") {{ product {{ {featured} }} }}
            }}
        }}
        """
    )
    project = data["project"]
    nested = [edge["node"]["product"] for edge in project["versions"]["edges"]]
    nested.append(project["version"]["product"])
    return project["product"]["featuredVersion"], [
        node["featuredVersion"] for node in nested
    ]


@pytest.mark.parametrize(
    "order, expected, featured_type",
    [
        ("", "v001", "latestDone"),
        ('(order: ["latest"])', "v002", "latest"),
        ('(order: ["latestDone"])', "v001", "latestDone"),
        ('(order: ["hero"])', "v001", "hero"),
    ],
)
def test_featured_version_of_version_product(
    temp_project: TempProject,
    graphql: GraphQL,
    product: dict[str, Any],
    order: str,
    expected: str,
    featured_type: str,
):
    top, nested = featured_versions(graphql, temp_project.name, product, order)
    assert top == {
        "id": product["versions"][expected],
        "featuredVersionType": featured_type,
    }
    assert len(nested) == 4  # v001, v002, hero and the single version
    assert nested == [top] * 4


@pytest.mark.parametrize(
    "order, featured_type",
    [("", "latest"), ('(order: ["hero", "latestDone"])', None)],
)
def test_featured_version_fallback_of_version_product(
    temp_project: TempProject,
    graphql: GraphQL,
    wip_product: dict[str, Any],
    order: str,
    featured_type: str | None,
):
    top, nested = featured_versions(graphql, temp_project.name, wip_product, order)
    if featured_type is None:
        assert top is None
    else:
        expected = wip_product["versions"]["v001"]
        assert top == {"id": expected, "featuredVersionType": featured_type}
    assert nested == [top] * 2


def test_featured_version_of_version_products_in_two_projects(
    api: httpx.Client,
    graphql: GraphQL,
    temp_project: TempProject,
    product: dict[str, Any],
    wip_product: dict[str, Any],
):
    """Nested loads from two projects of one request can share a batch."""
    with create_temp_project(api) as other:
        folder_id = other.create(
            "folder", name="other", folderType=other.folder_types[0]
        )
        product_id = other.create(
            "product", name="render", folderId=folder_id, productType="render"
        )
        version_id = other.create("version", version=1, productId=product_id)

        # latest version of each product
        expected = {
            product["id"]: product["versions"]["v002"],
            wip_product["id"]: wip_product["versions"]["v001"],
            product_id: version_id,
        }
        names = [temp_project.name, other.name] * 5
        query = " ".join(
            f'p{i}: project(name: "{name}") {{ versions {{ edges {{ node {{ '
            'product { id featuredVersion(order: ["latest"]) { id } } } } } }'
            for i, name in enumerate(names)
        )
        for _ in range(5):
            data = graphql(f"{{ {query} }}")
            seen = set()
            for i in range(len(names)):
                for edge in data[f"p{i}"]["versions"]["edges"]:
                    node = edge["node"]["product"]
                    assert node["featuredVersion"] == {"id": expected[node["id"]]}
                    seen.add(node["id"])
            assert seen == set(expected)

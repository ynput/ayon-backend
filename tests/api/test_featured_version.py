"""Featured version of a product (GraphQL `product.featuredVersion`)."""

from typing import Any

import pytest

from .conftest import GraphQL, TempProject


@pytest.fixture(scope="module")
def product(temp_project: TempProject) -> dict[str, Any]:
    """A product with a done v001, a newer v002 and a hero of v001.

    Each version has a comment of its own.
    """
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

    for name, version_id in ids.items():
        response = project.api.post(
            f"/api/projects/{project.name}/versions/{version_id}/activities",
            json={"activityType": "comment", "body": f"comment on {name}"},
        )
        assert response.status_code == 201, response.text

    return {"id": product_id, "versions": ids}


@pytest.mark.parametrize(
    "order, expected",
    [("latest", "v002"), ("latestDone", "v001"), ("hero", "v001")],
)
def test_featured_version_latest_comments(
    temp_project: TempProject,
    graphql: GraphQL,
    product: dict[str, Any],
    order: str,
    expected: str,
):
    # A fragment, like the web client uses
    data = graphql(
        f"""
        {{
            project(name: "{temp_project.name}") {{
                product(id: "{product["id"]}") {{
                    featuredVersion(order: ["{order}"]) {{ ...Featured }}
                }}
            }}
        }}
        fragment Featured on VersionNode {{
            id
            latestComments {{ body }}
        }}
        """
    )
    featured = data["project"]["product"]["featuredVersion"]
    assert featured["id"] == product["versions"][expected]
    bodies = [c["body"] for c in featured["latestComments"]]
    assert bodies == [f"comment on {expected}"]

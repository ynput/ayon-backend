"""Sorting products and versions by folder type.

Folder types are sorted in the order the project anatomy defines them,
like the folders query does, not alphabetically.
"""

from collections.abc import Iterator

import httpx
import pytest

from .conftest import GraphQL, TempProject, create_temp_project


@pytest.fixture(scope="module")
def project(api: httpx.Client) -> Iterator[tuple[TempProject, list[str]]]:
    """A project whose anatomy order of three folder types is not alphabetical.

    Yields the project and those folder types in their anatomy order.
    Each has a folder with one product and one version, created in
    alphabetical order.
    """
    with create_temp_project(api) as project:
        a, b, c = sorted(project.folder_types)[:3]
        anatomy_order = [c, a, b]

        url = f"/api/projects/{project.name}"
        types = {t["name"]: t for t in api.get(url).json()["folderTypes"]}
        reordered = anatomy_order + [n for n in types if n not in anatomy_order]
        response = api.patch(url, json={"folderTypes": [types[n] for n in reordered]})
        assert response.status_code == 204, response.text
        stored = [t["name"] for t in api.get(url).json()["folderTypes"]]
        assert stored == reordered

        for folder_type in sorted(anatomy_order):
            folder_id = project.create(
                "folder", name=folder_type.lower(), folderType=folder_type
            )
            product_id = project.create(
                "product", name="render", productType="render", folderId=folder_id
            )
            project.create("version", version=1, productId=product_id)

        yield project, anatomy_order


def query(graphql: GraphQL, project_name: str, entities: str, sort_by: str) -> list:
    """Return the folder types of the entities in the order they are listed."""
    if entities == "folders":
        node = "folderType"
    elif entities == "products":
        node = "id folderId"
    else:
        node = "id product { folderId }"
    data = graphql(
        f'{{ project(name: "{project_name}") {{ '
        f'{entities}(sortBy: "{sort_by}") {{ edges {{ node {{ {node} }} }} }} }} }}'
    )
    nodes = [edge["node"] for edge in data["project"][entities]["edges"]]
    if entities == "folders":
        return [n["folderType"] for n in nodes]

    folders = graphql(
        f'{{ project(name: "{project_name}") {{ '
        "folders { edges { node { id folderType } } } } }"
    )
    folder_types = {
        e["node"]["id"]: e["node"]["folderType"]
        for e in folders["project"]["folders"]["edges"]
    }
    if entities == "products":
        return [folder_types[n["folderId"]] for n in nodes]
    return [folder_types[n["product"]["folderId"]] for n in nodes]


@pytest.mark.parametrize("entities", ["folders", "products", "versions"])
@pytest.mark.parametrize("descending", [False, True])
def test_sort_by_folder_type(graphql: GraphQL, project, entities, descending):
    temp_project, anatomy_order = project
    sort_by = "-folderType" if descending else "folderType"
    expected = anatomy_order[::-1] if descending else anatomy_order
    assert query(graphql, temp_project.name, entities, sort_by) == expected

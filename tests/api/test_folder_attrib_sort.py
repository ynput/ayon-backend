"""Sorting versions, products and list items by their folder's attributes.

`folderAttrib.<name>` sorts by the attribute of the folder the entity is in
(inherited values included). The values 2, 10 and 100 are sorted wrongly
as text, so they also check that integer attributes are sorted as numbers.
"""

import json
import uuid
from typing import Any

import pytest

from .conftest import GraphQL, TempProject

ASCENDING = ["b", "a", "c"]


class FolderFixture:
    """Folders a (frameStart 10), b (2) and c (100, inherited from seq).

    Each folder has a task and a product with one version (whose own
    frameStart sorts the other way), plus lists of the folders, tasks,
    products and versions.
    """

    def __init__(self, project: TempProject):
        self.project = project
        folder_type = project.folder_types[0]
        seq = project.create(
            "folder", name="seq", folderType=folder_type, attrib={"frameStart": 100}
        )
        frame_starts = {"a": 10, "b": 2, "c": None}
        self.folders: dict[str, str] = {}
        self.tasks: dict[str, str] = {}
        self.products: dict[str, str] = {}
        self.versions: dict[str, str] = {}
        for name, frame_start in frame_starts.items():
            attrib = {} if frame_start is None else {"frameStart": frame_start}
            folder_id = project.create(
                "folder",
                name=name,
                folderType=folder_type,
                parentId=seq,
                attrib=attrib,
            )
            self.folders[name] = folder_id
            self.tasks[name] = project.create(
                "task", name="comp", taskType=project.task_types[0], folderId=folder_id
            )
            self.products[name] = project.create(
                "product", name="render", productType="render", folderId=folder_id
            )
            self.versions[name] = project.create(
                "version",
                version=1,
                productId=self.products[name],
                attrib={"frameStart": 1000 - (frame_start or 100)},
            )
        self.lists = {
            "folder": self.create_list("folder", self.folders),
            "task": self.create_list("task", self.tasks),
            "product": self.create_list("product", self.products),
            "version": self.create_list("version", self.versions),
        }

    def create_list(self, entity_type: str, entities: dict[str, str]) -> str:
        list_id = uuid.uuid4().hex
        response = self.project.api.post(
            f"/api/projects/{self.project.name}/lists",
            json={
                "id": list_id,
                "label": f"{entity_type}s {list_id[:8]}",
                "entityType": entity_type,
                # in the order the sorting must change
                "items": [{"entityId": entities[name]} for name in ["c", "a", "b"]],
            },
        )
        assert response.status_code == 201, response.text
        return list_id

    def name_of(self, entity_id: str) -> str:
        for entities in (self.folders, self.tasks, self.products, self.versions):
            for name, id in entities.items():
                if id == entity_id:
                    return name
        raise KeyError(entity_id)


@pytest.fixture(scope="module")
def folders(temp_project: TempProject) -> FolderFixture:
    return FolderFixture(temp_project)


def query_sorted(
    graphql: GraphQL,
    folders: FolderFixture,
    connection: str,
    edge_fields: str,
    descending: bool,
    list_id: str | None = None,
) -> list[dict[str, Any]]:
    """Page through a sorted connection one item at a time, return its edges."""
    sort_by = json.dumps([f"{'-' if descending else ''}folderAttrib.frameStart"])
    edges: list[dict[str, Any]] = []
    after = ""
    seen: set[str] = set()
    while True:
        args = f"first: 1, sortBy: {sort_by}"
        if after:
            args += f', after: "{after}"'
        query = (
            f"{connection}({args}) "
            f"{{ pageInfo {{ hasNextPage endCursor }} edges {{ {edge_fields} }} }}"
        )
        if list_id:
            query = f'entityList(id: "{list_id}") {{ {query} }}'
        data = graphql(f'{{ project(name: "{folders.project.name}") {{ {query} }} }}')
        page = data["project"]
        if list_id:
            page = page["entityList"]
        page = page[connection]
        edges.extend(page["edges"])
        if not page["pageInfo"]["hasNextPage"]:
            return edges
        after = page["pageInfo"]["endCursor"]
        assert after and after not in seen, "paging did not advance"
        seen.add(after)


def expected(descending: bool) -> list[str]:
    return ASCENDING[::-1] if descending else ASCENDING


@pytest.mark.parametrize("descending", [False, True])
def test_sort_versions(graphql: GraphQL, folders: FolderFixture, descending: bool):
    edges = query_sorted(graphql, folders, "versions", "node { id }", descending)
    names = [folders.name_of(edge["node"]["id"]) for edge in edges]
    assert names == expected(descending)


@pytest.mark.parametrize("descending", [False, True])
def test_sort_products(graphql: GraphQL, folders: FolderFixture, descending: bool):
    edges = query_sorted(graphql, folders, "products", "node { folderId }", descending)
    names = [folders.name_of(edge["node"]["folderId"]) for edge in edges]
    assert names == expected(descending)


@pytest.mark.parametrize("entity_type", ["folder", "task", "product", "version"])
@pytest.mark.parametrize("descending", [False, True])
def test_sort_list_items(
    graphql: GraphQL, folders: FolderFixture, entity_type: str, descending: bool
):
    list_id = folders.lists[entity_type]
    edges = query_sorted(graphql, folders, "items", "entityId", descending, list_id)
    names = [folders.name_of(edge["entityId"]) for edge in edges]
    assert names == expected(descending)

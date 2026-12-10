"""Sorting products and versions by folder type, and versions by task type.

Folder and task types are sorted in the order the project anatomy defines
them, like the folders and tasks queries do, not alphabetically.
"""

from collections.abc import Iterator

import httpx
import pytest

from .conftest import GraphQL, TempProject, create_temp_project


def reorder(api: httpx.Client, project_name: str, key: str, first: list[str]) -> None:
    """Put the given types first in the project anatomy, in that order."""
    url = f"/api/projects/{project_name}"
    types = {t["name"]: t for t in api.get(url).json()[key]}
    reordered = first + [n for n in types if n not in first]
    response = api.patch(url, json={key: [types[n] for n in reordered]})
    assert response.status_code == 204, response.text
    stored = [t["name"] for t in api.get(url).json()[key]]
    assert stored == reordered


@pytest.fixture(scope="module")
def project(api: httpx.Client) -> Iterator[tuple[TempProject, list[str], list[str]]]:
    """A project whose anatomy orders of three folder types and three task
    types are not alphabetical (and differ from each other).

    Yields the project and those folder and task types in their anatomy
    order. Each folder type has a folder with one task, one product and one
    version of that task, created in alphabetical order of the folder type.
    """
    with create_temp_project(api) as project:
        a, b, c = sorted(project.folder_types)[:3]
        folder_order = [c, a, b]
        reorder(api, project.name, "folderTypes", folder_order)

        a, b, c = sorted(project.task_types)[:3]
        task_order = [b, c, a]
        reorder(api, project.name, "taskTypes", task_order)

        for folder_type, task_type in zip(sorted(folder_order), sorted(task_order)):
            folder_id = project.create(
                "folder", name=folder_type.lower(), folderType=folder_type
            )
            task_id = project.create(
                "task", name=task_type.lower(), taskType=task_type, folderId=folder_id
            )
            product_id = project.create(
                "product", name="render", productType="render", folderId=folder_id
            )
            project.create("version", version=1, productId=product_id, taskId=task_id)

        yield project, folder_order, task_order


# Where each entity's folder type and task type are read from
FOLDER_TYPE = {
    "folders": "folderType",
    "products": "folder { folderType }",
    "versions": "product { folder { folderType } }",
}
TASK_TYPE = {"tasks": "taskType", "versions": "task { taskType }"}


def query(
    graphql: GraphQL, project_name: str, entities: str, sort_by: str, field: str
) -> list:
    """Return the (nested) field of the entities in the order they are listed."""
    data = graphql(
        f'{{ project(name: "{project_name}") {{ '
        f'{entities}(sortBy: "{sort_by}") {{ edges {{ node {{ {field} }} }} }} }} }}'
    )
    values = []
    for edge in data["project"][entities]["edges"]:
        value = edge["node"]
        while isinstance(value, dict):
            (value,) = value.values()
        values.append(value)
    return values


@pytest.mark.parametrize("entities", ["folders", "products", "versions"])
@pytest.mark.parametrize("descending", [False, True])
def test_sort_by_folder_type(graphql: GraphQL, project, entities, descending):
    temp_project, folder_order, _ = project
    sort_by = "-folderType" if descending else "folderType"
    expected = folder_order[::-1] if descending else folder_order
    field = FOLDER_TYPE[entities]
    assert query(graphql, temp_project.name, entities, sort_by, field) == expected


@pytest.mark.parametrize("entities", ["tasks", "versions"])
@pytest.mark.parametrize("descending", [False, True])
def test_sort_by_task_type(graphql: GraphQL, project, entities, descending):
    temp_project, _, task_order = project
    sort_by = "-taskType" if descending else "taskType"
    expected = task_order[::-1] if descending else task_order
    field = TASK_TYPE[entities]
    assert query(graphql, temp_project.name, entities, sort_by, field) == expected

"""Cursors of entity list items the user can't access.

Items whose entity is in a folder the user can't read are returned without
their entity (`node` is null). Their cursors must not carry the entity's
values the list is sorted by, and paging must still return every item once,
in the same order.
"""

import base64
import json
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from .conftest import TempProject

# Values of the entities the user can't access
SECRETS = ["777.25", "888.75", "Classified"]


class Fixture:
    """Folders /open/o1..o3 (readable) and /hidden/h1, h2, and a list of them.

    folder  fps      label
    o1      24       -
    o2      30       Alpha
    o3      800      -
    h1      777.25   Classified one
    h2      888.75   Classified two
    """

    def __init__(self, project: TempProject, user: httpx.Client):
        self.project = project
        self.user = user
        folder_type = project.folder_types[0]
        open_id = project.create("folder", name="open", folderType=folder_type)
        hidden_id = project.create("folder", name="hidden", folderType=folder_type)
        folders = [
            ("o1", open_id, 24.0, None),
            ("h1", hidden_id, 777.25, "Classified one"),
            ("o2", open_id, 30.0, "Alpha"),
            ("h2", hidden_id, 888.75, "Classified two"),
            ("o3", open_id, 800.0, None),
        ]
        self.folders: dict[str, str] = {}
        for name, parent_id, fps, label in folders:
            data: dict[str, Any] = {"attrib": {"fps": fps}}
            if label:
                data["label"] = label
            self.folders[name] = project.create(
                "folder",
                name=name,
                folderType=folder_type,
                parentId=parent_id,
                **data,
            )
        self.list_id = uuid.uuid4().hex
        payload = {
            "id": self.list_id,
            "label": "cursors",
            "entityType": "folder",
            "items": [{"entityId": entity_id} for entity_id in self.folders.values()],
        }
        url = f"/api/projects/{project.name}/lists"
        response = project.api.post(url, json=payload)
        assert response.status_code == 201, response.text

    def names(self, edges: list[dict[str, Any]]) -> list[str]:
        by_id = {entity_id: name for name, entity_id in self.folders.items()}
        return [by_id[edge["entityId"]] for edge in edges]

    def query(self, client: httpx.Client, sort_by: list[str], **args: Any):
        """Return a page of the list items."""
        args_str = "".join(
            f", {key}: {json.dumps(value)}"
            for key, value in args.items()
            if value is not None
        )
        query = (
            f'{{ project(name: "{self.project.name}") {{ '
            f'entityList(id: "{self.list_id}") {{ '
            f"items(sortBy: {json.dumps(sort_by)}{args_str}) {{ "
            "pageInfo { hasNextPage hasPreviousPage startCursor endCursor } "
            "edges { id entityId cursor node { id } } } } } }"
        )
        response = client.post("/graphql", json={"query": query})
        assert response.status_code == 200, response.text
        result = response.json()
        assert not result.get("errors"), result["errors"]
        return result["data"]["project"]["entityList"]["items"]


@pytest.fixture(scope="module")
def cursors(
    api: httpx.Client, other_user: httpx.Client, temp_project: TempProject
) -> Iterator[Fixture]:
    fixture = Fixture(temp_project, other_user)
    user_name = other_user.get("/api/users/me").json()["name"]
    group = f"apitest_{uuid.uuid4().hex[:8]}"
    group_url = f"/api/accessGroups/{group}/_"
    access = {"access_type": "hierarchy", "path": "open"}
    response = api.put(
        group_url, json={"read": {"enabled": True, "access_list": [access]}}
    )
    assert response.status_code == 204, response.text
    try:
        response = api.patch(
            f"/api/users/{user_name}/accessGroups",
            json={
                "accessGroups": [
                    {"project": temp_project.name, "accessGroups": [group]}
                ]
            },
        )
        assert response.status_code == 204, response.text

        # Access groups reload asynchronously
        def masked() -> list[str]:
            edges = fixture.query(other_user, ["position"])["edges"]
            return [n for n, e in zip(fixture.names(edges), edges) if not e["node"]]

        for _ in range(50):
            if masked() == ["h1", "h2"]:
                break
            time.sleep(0.2)
        assert masked() == ["h1", "h2"]
        yield fixture
    finally:
        api.delete(group_url)


def decoded(cursor: str | None) -> str:
    """The cursor as the client can read it."""
    if not cursor:
        return ""
    try:
        return base64.b64decode(cursor).decode()
    except ValueError:
        return cursor


def pages(
    fixture: Fixture,
    client: httpx.Client,
    sort_by: list[str],
    size: int,
    backwards: bool = False,
    **args: Any,
) -> tuple[list[str], list[str]]:
    """Page through the list, return the names and all cursors returned."""
    names: list[str] = []
    cursors: list[str] = []
    cursor = None
    for _ in range(20):
        if backwards:
            page = fixture.query(client, sort_by, last=size, before=cursor, **args)
        else:
            page = fixture.query(client, sort_by, first=size, after=cursor, **args)
        names.extend(fixture.names(page["edges"]))
        info = page["pageInfo"]
        cursors.extend(edge["cursor"] for edge in page["edges"])
        cursors.extend([info["startCursor"], info["endCursor"]])
        more = info["hasPreviousPage"] if backwards else info["hasNextPage"]
        if not more:
            break
        cursor = info["endCursor"]
    if backwards:
        names.reverse()
    return names, cursors


@pytest.mark.parametrize(
    "sort_by, expected",
    [
        (["attrib.fps"], ["o1", "o2", "h1", "o3", "h2"]),
        (["-entityAttrib.fps"], ["h2", "o3", "h1", "o2", "o1"]),
        # NULL labels sort last
        (["entityLabel"], ["o2", "h1", "h2", "o1", "o3"]),
        (["entityActive"], ["o1", "h1", "o2", "h2", "o3"]),
        (["entityCreatedAt"], ["o1", "h1", "o2", "h2", "o3"]),
        (["-entityUpdatedAt"], ["o3", "h2", "o2", "h1", "o1"]),
    ],
)
def test_masked_item_cursors(
    api: httpx.Client,
    cursors: Fixture,
    sort_by: list[str],
    expected: list[str],
) -> None:
    user = cursors.user
    assert cursors.names(cursors.query(api, sort_by)["edges"]) == expected
    assert cursors.names(cursors.query(user, sort_by)["edges"]) == expected

    returned: list[str] = []
    for size in (1, 2):
        for backwards in (False, True):
            names, page_cursors = pages(cursors, user, sort_by, size, backwards)
            assert names == expected, (size, backwards)
            returned.extend(page_cursors)

    for cursor in returned:
        for secret in SECRETS:
            assert secret not in decoded(cursor)


def test_accessible_only(cursors: Fixture) -> None:
    sort_by = ["attrib.fps"]
    names, _ = pages(cursors, cursors.user, sort_by, 1, accessibleOnly=True)
    assert names == ["o1", "o2", "o3"]

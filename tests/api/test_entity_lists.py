"""Attributes of entity list items: values of the item over the entity's.

The item fields are tested without the database in
tests/unit/test_entity_list_items.py. These tests cover sorting and
filtering in SQL and saving the items using the REST API.
"""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from .conftest import GraphQL, TempProject

ITEMS_FIELDS = "edges { id entityId position attrib entityAttrib ownAttrib allAttrib }"


def new_id() -> str:
    return uuid.uuid4().hex


class ListFixture:
    """Folders a, b, c under seq (fps 50) and a list of them.

    entity fps   item fps   attrib fps
    a  24        60         60
    b  30        None       30 (an empty item value doesn't override)
    c  50 (seq)  -          50
    """

    def __init__(self, project: TempProject):
        self.project = project
        folder_type = project.folder_types[0]
        seq = project.create(
            "folder", name="seq", folderType=folder_type, attrib={"fps": 50.0}
        )
        self.folders = {
            "a": project.create(
                "folder",
                name="a",
                folderType=folder_type,
                parentId=seq,
                attrib={"fps": 24.0},
            ),
            "b": project.create(
                "folder",
                name="b",
                folderType=folder_type,
                parentId=seq,
                attrib={"fps": 30.0},
            ),
            "c": project.create(
                "folder", name="c", folderType=folder_type, parentId=seq
            ),
        }
        self.task = project.create(
            "task",
            name="comp",
            taskType=project.task_types[0],
            folderId=self.folders["c"],
        )
        self.item_ids = {name: new_id() for name in self.folders}
        self.list_id = self.create_list(
            "folder",
            [
                (self.item_ids["a"], self.folders["a"], {"fps": 60.0, "listNote": "x"}),
                (self.item_ids["b"], self.folders["b"], {"fps": None}),
                (self.item_ids["c"], self.folders["c"], {}),
            ],
            attributes=["listNote"],
        )

    @property
    def api(self) -> httpx.Client:
        return self.project.api

    def url(self, path: str = "") -> str:
        return f"/api/projects/{self.project.name}/lists{path}"

    def create_list(
        self,
        entity_type: str,
        items: list[tuple[str, str, dict[str, Any]]],
        attributes: list[str] | None = None,
    ) -> str:
        list_id = new_id()
        payload = {
            "id": list_id,
            "label": f"list {list_id[:8]}",
            "entityType": entity_type,
            "items": [
                {"id": item_id, "entityId": entity_id, "attrib": attrib}
                for item_id, entity_id, attrib in items
            ],
        }
        response = self.api.post(self.url(), json=payload)
        assert response.status_code == 201, response.text
        if attributes:
            definitions = [
                {"name": name, "data": {"type": "string", "title": name}}
                for name in attributes
            ]
            url = self.url(f"/{list_id}/attributes")
            response = self.api.put(url, json=definitions)
            assert response.status_code == 200, response.text
        return list_id

    def get_items(self, list_id: str | None = None) -> list[dict[str, Any]]:
        """Items of the list using the REST API (in their order)."""
        response = self.api.get(self.url(f"/{list_id or self.list_id}"))
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        return sorted(items, key=lambda item: item["position"])

    def patch_items(self, items: list[dict[str, Any]]) -> None:
        response = self.api.patch(
            self.url(f"/{self.list_id}/items"),
            json={"mode": "merge", "items": items},
        )
        assert response.status_code == 200, response.text


@pytest.fixture(scope="module")
def lists(temp_project: TempProject) -> ListFixture:
    return ListFixture(temp_project)


def query_items(
    graphql: GraphQL,
    lists: ListFixture,
    list_id: str | None = None,
    sort_by: list[str] | None = None,
    filter: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    args = []
    if sort_by is not None:
        args.append(f"sortBy: {json.dumps(sort_by)}")
    if filter is not None:
        args.append(f"filter: {json.dumps(json.dumps(filter))}")
    args_str = f"({', '.join(args)})" if args else ""
    data = graphql(
        f'{{ project(name: "{lists.project.name}") {{ '
        f'entityList(id: "{list_id or lists.list_id}") {{ '
        f"items{args_str} {{ {ITEMS_FIELDS} }} }} }} }}"
    )
    return data["project"]["entityList"]["items"]["edges"]


def names(lists: ListFixture, items: list[dict[str, Any]]) -> list[str]:
    by_id = {entity_id: name for name, entity_id in lists.folders.items()}
    return [by_id[item["entityId"]] for item in items]


def fps_filter(key: str, value: float) -> dict[str, Any]:
    return {"conditions": [{"key": f"{key}.fps", "operator": "eq", "value": value}]}


#
# Values
#


def test_item_values(graphql: GraphQL, lists: ListFixture):
    result = query_items(graphql, lists)
    items = dict(zip(names(lists, result), result, strict=True))
    assert items["a"]["attrib"]["fps"] == 60
    assert items["a"]["attrib"]["listNote"] == "x"
    assert items["a"]["entityAttrib"]["fps"] == 24
    assert "listNote" not in items["a"]["entityAttrib"]
    assert sorted(items["a"]["ownAttrib"]) == ["fps", "listNote"]
    assert json.loads(items["a"]["allAttrib"]) == items["a"]["attrib"]

    # An empty item value doesn't override the entity's
    assert items["b"]["attrib"]["fps"] == 30
    assert items["b"]["ownAttrib"] == []

    # Inherited from the parent folder
    assert items["c"]["attrib"]["fps"] == 50
    assert items["c"]["entityAttrib"]["fps"] == 50


@pytest.mark.parametrize("sort_by", ["active", "-active"])
def test_page_lists_by_active(
    graphql: GraphQL, temp_project: TempProject, sort_by: str
):
    for active in (True, False, True):
        payload = {"label": new_id(), "entityType": "folder", "active": active}
        url = f"/api/projects/{temp_project.name}/lists"
        response = temp_project.api.post(url, json=payload)
        assert response.status_code == 201, response.text

    def page(**args: Any) -> dict[str, Any]:
        args_str = ", ".join(f"{k}: {json.dumps(v)}" for k, v in args.items())
        data = graphql(
            f'{{ project(name: "{temp_project.name}") {{ '
            f"entityLists(sortBy: {json.dumps([sort_by])}, {args_str}) {{ "
            "pageInfo { hasNextPage endCursor } edges { node { id active } } } } }"
        )
        return data["project"]["entityLists"]

    expected = [edge["node"] for edge in page(first=100)["edges"]]
    assert {node["active"] for node in expected} == {True, False}

    result = page(first=1)
    nodes = [edge["node"] for edge in result["edges"]]
    while result["pageInfo"]["hasNextPage"]:
        result = page(first=1, after=result["pageInfo"]["endCursor"])
        nodes.extend(edge["node"] for edge in result["edges"])
    assert nodes == expected


def test_list_attributes_of_several_lists(graphql: GraphQL, lists: ListFixture):
    """Each list's items use the attribute config of their own list."""
    entity_id = lists.folders["a"]
    attrib = {"listOne": "1", "listTwo": "2"}
    list1 = lists.create_list(
        "folder", [(new_id(), entity_id, attrib)], attributes=["listOne"]
    )
    list2 = lists.create_list(
        "folder", [(new_id(), entity_id, attrib)], attributes=["listTwo"]
    )
    data = graphql(
        f'{{ project(name: "{lists.project.name}") {{ '
        f'entityLists(ids: ["{list1}", "{list2}"]) {{ edges {{ node {{ id '
        f"items {{ {ITEMS_FIELDS} }} }} }} }} }} }}"
    )
    result = {
        edge["node"]["id"]: edge["node"]["items"]["edges"][0]
        for edge in data["project"]["entityLists"]["edges"]
    }
    assert result[list1]["ownAttrib"] == ["listOne"]
    assert "listTwo" not in result[list1]["attrib"]
    assert result[list2]["ownAttrib"] == ["listTwo"]
    assert "listOne" not in result[list2]["attrib"]


#
# Sorting and filtering
#


@pytest.mark.parametrize(
    "sort_by, expected",
    [
        (["entityAttrib.fps"], ["a", "b", "c"]),
        (["-entityAttrib.fps"], ["c", "b", "a"]),
        (["attrib.fps"], ["b", "c", "a"]),
        (["-attrib.fps"], ["a", "c", "b"]),
    ],
)
def test_sort(graphql: GraphQL, lists: ListFixture, sort_by, expected):
    assert names(lists, query_items(graphql, lists, sort_by=sort_by)) == expected


@pytest.mark.parametrize(
    "key, value, expected",
    [
        ("entityAttrib", 24.0, ["a"]),
        ("entityAttrib", 60.0, []),
        # inherited from the parent folder
        ("entityAttrib", 50.0, ["c"]),
        ("attrib", 60.0, ["a"]),
        ("attrib", 24.0, []),
        # an empty item value doesn't override the entity's
        ("attrib", 30.0, ["b"]),
        ("attrib", 50.0, ["c"]),
    ],
)
def test_filter(graphql: GraphQL, lists: ListFixture, key, value, expected):
    items = query_items(graphql, lists, filter=fps_filter(key, value))
    assert names(lists, items) == expected


@pytest.mark.parametrize("key, allowed", [("label", True), ("data.foo", False)])
def test_list_filter_columns(lists: ListFixture, key: str, allowed: bool):
    """Lists can only be filtered by the columns in FILTER_OPTIONS."""
    condition = {"key": key, "operator": "eq", "value": "x"}
    query = (
        f'{{ project(name: "{lists.project.name}") {{ '
        f"entityLists(filter: {json.dumps(json.dumps({'conditions': [condition]}))}) "
        "{ edges { node { id } } } } }"
    )
    response = lists.api.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    errors = [e["message"] for e in response.json().get("errors") or []]
    assert errors == ([] if allowed else [f"Invalid key: {key.split('.')[0]}"])


def test_task_items(graphql: GraphQL, lists: ListFixture):
    """Tasks inherit the values of their folder"""
    list_id = lists.create_list("task", [(new_id(), lists.task, {"fps": 25.0})])
    [item] = query_items(graphql, lists, list_id=list_id)
    assert item["attrib"]["fps"] == 25
    assert item["entityAttrib"]["fps"] == 50

    items = query_items(
        graphql, lists, list_id=list_id, filter=fps_filter("entityAttrib", 50.0)
    )
    assert [item["entityId"] for item in items] == [lists.task]
    items = query_items(
        graphql, lists, list_id=list_id, filter=fps_filter("entityAttrib", 25.0)
    )
    assert items == []


def test_latest_comments(graphql: GraphQL, lists: ListFixture):
    """Each item has the 5 newest comments of its own entity"""
    project = lists.project
    comments = {"a": [f"a{i}" for i in range(6)], "b": ["b0"], "c": []}
    for name, bodies in comments.items():
        for body in bodies:
            response = lists.api.post(
                f"/api/projects/{project.name}/folders/{lists.folders[name]}"
                "/activities",
                json={"activityType": "comment", "body": body},
            )
            assert response.status_code == 201, response.text

    data = graphql(
        f'{{ project(name: "{project.name}") {{ '
        f'entityList(id: "{lists.list_id}") {{ items {{ edges {{ entityId '
        "node { ... on FolderNode { latestComments { body } } } } } } } }"
    )
    edges = data["project"]["entityList"]["items"]["edges"]
    result = {
        name: [c["body"] for c in edge["node"]["latestComments"]]
        for name, edge in zip(names(lists, edges), edges, strict=True)
    }
    assert result == {"a": ["a5", "a4", "a3", "a2", "a1"], "b": ["b0"], "c": []}


#
# Duplicating
#


def test_duplicate_list(lists: ListFixture):
    list_id = lists.list_id
    original = lists.api.get(lists.url(f"/{list_id}")).json()

    response = lists.api.post(lists.url(f"/{list_id}/duplicate"))
    assert response.status_code == 201, response.text
    summary = response.json()
    assert summary["label"] == f"{original['label']} (copy)"
    assert summary["count"] == len(original["items"])
    assert summary["id"] != list_id

    copy = lists.api.get(lists.url(f"/{summary['id']}")).json()
    assert copy["active"] is True
    assert copy["data"]["attributes"] == original["data"]["attributes"]
    assert [i["entityId"] for i in copy["items"]] == [
        i["entityId"] for i in original["items"]
    ]
    assert not {i["id"] for i in copy["items"]} & {i["id"] for i in original["items"]}
    assert [i["folderPath"] for i in copy["items"]] == [
        i["folderPath"] for i in original["items"]
    ]

    # The next copy gets the next free label
    response = lists.api.post(lists.url(f"/{list_id}/duplicate"))
    assert response.json()["label"] == f"{original['label']} (copy 2)"

    # Explicit label, taken label
    response = lists.api.post(
        lists.url(f"/{list_id}/duplicate"), json={"label": f"copy {new_id()}"}
    )
    assert response.status_code == 201, response.text
    response = lists.api.post(
        lists.url(f"/{list_id}/duplicate"), json={"label": original["label"]}
    )
    assert response.status_code == 409, response.text

    # Explicit id
    explicit_id = new_id()
    response = lists.api.post(
        lists.url(f"/{list_id}/duplicate"), json={"id": explicit_id}
    )
    assert response.status_code == 201, response.text
    assert response.json()["id"] == explicit_id

    # Taken id
    response = lists.api.post(
        lists.url(f"/{list_id}/duplicate"), json={"id": explicit_id}
    )
    assert response.status_code == 409, response.text


#
# Saving items (merge)
#


def test_merge_keeps_positions(lists: ListFixture):
    """Items without a position given stay where they are."""
    ids = lists.item_ids
    order = [item["id"] for item in lists.get_items()]
    assert order == [ids["a"], ids["b"], ids["c"]]

    lists.patch_items([{"id": ids["c"], "attrib": {"listNote": "z"}}])
    items = lists.get_items()
    assert [item["id"] for item in items] == order
    assert items[2]["attrib"]["listNote"] == "z"

    # Given positions are used (as when reordering in the Lists page)
    reordered = [ids["c"], ids["a"], ids["b"]]
    lists.patch_items([{"id": id, "position": i} for i, id in enumerate(reordered)])
    assert [item["id"] for item in lists.get_items()] == reordered

    # Restore the order for the other tests
    lists.patch_items([{"id": id, "position": i} for i, id in enumerate(order)])
    assert [item["id"] for item in lists.get_items()] == order


def test_merge_adds_new_items_at_the_end(lists: ListFixture):
    list_id = lists.create_list(
        "folder",
        [(new_id(), lists.folders["a"], {}), (new_id(), lists.folders["b"], {})],
    )
    response = lists.api.patch(
        lists.url(f"/{list_id}/items"),
        json={"mode": "merge", "items": [{"entityId": lists.folders["c"]}]},
    )
    assert response.status_code == 200, response.text
    entity_ids = [item["entityId"] for item in lists.get_items(list_id)]
    assert entity_ids == [lists.folders[name] for name in ("a", "b", "c")]


def test_changes_at_the_same_time_are_all_kept(lists: ListFixture):
    """Every write saves the whole list, it must not undo the others."""
    ids = list(lists.folders.values())
    item_ids = [new_id() for _ in ids]
    list_id = lists.create_list(
        "folder", [(i, e, {}) for i, e in zip(item_ids, ids, strict=True)]
    )
    url = lists.url(f"/{list_id}")
    requests: list[tuple[str, str]] = [
        ("PATCH", url),
        ("PATCH", f"{url}/items"),
        ("PATCH", f"{url}/items/{item_ids[0]}"),
        ("POST", f"{url}/items"),
    ]

    for n in range(5):
        order = item_ids[n % 3 :] + item_ids[: n % 3]
        added = new_id()
        positions = [{"id": i, "position": p} for p, i in enumerate(order)]
        payloads: list[dict[str, Any]] = [
            {"data": {"round": n}},
            {"mode": "merge", "items": positions},
            {"label": f"round {n}"},
            {"id": added, "entityId": ids[0]},
        ]
        with ThreadPoolExecutor(len(requests)) as pool:
            responses = pool.map(
                lambda request, json: lists.api.request(*request, json=json),
                requests,
                payloads,
            )
        assert all(r.status_code < 300 for r in responses)

        assert lists.api.get(url).json()["data"]["round"] == n
        items = lists.get_items(list_id)
        assert added in [item["id"] for item in items]
        assert [i["id"] for i in items if i["id"] in item_ids] == order
        assert {i["id"]: i["label"] for i in items}[item_ids[0]] == f"round {n}"


def test_unchanged_items_are_not_updated(lists: ListFixture):
    ids = lists.item_ids
    before = {item["id"]: item["updatedAt"] for item in lists.get_items()}
    lists.patch_items([{"id": ids["a"], "attrib": {"listNote": "changed"}}])
    after = {item["id"]: item["updatedAt"] for item in lists.get_items()}
    assert after[ids["a"]] != before[ids["a"]]
    assert after[ids["b"]] == before[ids["b"]]
    assert after[ids["c"]] == before[ids["c"]]


#
# Featured versions
#


class FeaturedVersions:
    """Products with versions where hero, latest done and latest differ.

    p1: v1 done, v2 done, v3 not done, hero of v1
    p2: v1, v2 not done, no hero
    p3: v1 done, hero of v1
    p4: created as v3 done, v2, v1 done (latest is the highest number)
    """

    def __init__(self, lists: ListFixture):
        project = lists.project
        statuses = lists.api.get(f"/api/projects/{project.name}").json()["statuses"]
        done = next(s["name"] for s in statuses if s.get("state") == "done")
        not_done = next(s["name"] for s in statuses if s.get("state") != "done")
        layout = {
            "p1": [(1, done), (2, done), (3, not_done), (-1, done)],
            "p2": [(1, not_done), (2, not_done)],
            "p3": [(1, done), (-1, done)],
            "p4": [(3, done), (2, not_done), (1, done)],
        }
        self.product_ids: list[str] = []
        self.versions: dict[str, str] = {}
        for product, versions in layout.items():
            product_id = project.create(
                "product",
                name=f"featured_{product}",
                folderId=lists.folders["a"],
                productType="render",
            )
            self.product_ids.append(product_id)
            for version, status in versions:
                self.versions[f"{product}v{version}"] = project.create(
                    "version", productId=product_id, version=version, status=status
                )
        self.list_id = lists.create_list(
            "version", [(new_id(), id, {}) for id in self.versions.values()]
        )


@pytest.fixture(scope="module")
def featured(lists: ListFixture) -> FeaturedVersions:
    return FeaturedVersions(lists)


@pytest.mark.parametrize(
    "flags, expected",
    [
        (["latest"], ["p1v3", "p2v2", "p3v1", "p4v3"]),
        (["latestDone"], ["p1v2", "p3v1", "p4v3"]),
        (["hero"], ["p1v1", "p3v1"]),
        (["latestDone", "latest"], ["p1v2", "p2v2", "p3v1", "p4v3"]),
        (["hero", "latestDone", "latest"], ["p1v1", "p2v2", "p3v1", "p4v3"]),
        (["latest", "hero"], ["p1v3", "p2v2", "p3v1", "p4v3"]),
        ([], []),
    ],
)
def test_featured_versions(
    graphql: GraphQL,
    lists: ListFixture,
    featured: FeaturedVersions,
    flags: list[str],
    expected: list[str],
):
    """List items and the versions query pick the same featured versions."""
    data = graphql(
        f'{{ project(name: "{lists.project.name}") {{ '
        f'entityList(id: "{featured.list_id}") {{ '
        f"items(featuredOnly: {json.dumps(flags)}) {{ edges {{ entityId }} }} }} "
        f"versions(productIds: {json.dumps(featured.product_ids)}, "
        f"featuredOnly: {json.dumps(flags)}) {{ edges {{ node {{ id }} }} }} }} }}"
    )
    project = data["project"]
    from_list = {e["entityId"] for e in project["entityList"]["items"]["edges"]}
    from_versions = {e["node"]["id"] for e in project["versions"]["edges"]}
    assert from_list == from_versions == {featured.versions[v] for v in expected}


def test_featured_hero_picks_newest_duplicate(graphql: GraphQL, lists: ListFixture):
    """An inactive v3 next to the active v3: hero takes the newer one everywhere.

    The status change of the old v3 moves its row after the new one on disk:
    without an explicit order the hero candidate picked it.
    """
    project = lists.project
    product_id = project.create(
        "product",
        name="featured_hero_duplicate",
        folderId=lists.folders["a"],
        productType="render",
    )
    old_id = project.create("version", productId=product_id, version=3, active=False)
    new_id_ = project.create("version", productId=product_id, version=3)
    result = project.op(
        "update", "version", old_id, data={"status": project.statuses[-1]}
    )
    assert result["success"], result
    hero_id = project.create("version", productId=product_id, version=-3)
    list_id = lists.create_list(
        "version", [(new_id(), id, {}) for id in (old_id, new_id_, hero_id)]
    )

    data = graphql(
        f'{{ project(name: "{project.name}") {{ '
        f'products(ids: ["{product_id}"]) {{ edges {{ node {{ '
        'featuredVersion(order: ["hero"]) { id } } } } '
        f'entityList(id: "{list_id}") {{ '
        'items(featuredOnly: ["hero"]) { edges { entityId } } } '
        f'versions(productIds: ["{product_id}"], featuredOnly: ["hero"]) '
        "{ edges { node { id } } } } }"
    )
    project_data = data["project"]
    product = project_data["products"]["edges"][0]["node"]
    assert product["featuredVersion"]["id"] == new_id_
    from_list = [e["entityId"] for e in project_data["entityList"]["items"]["edges"]]
    assert from_list == [new_id_]
    from_versions = [e["node"]["id"] for e in project_data["versions"]["edges"]]
    assert from_versions == [new_id_]


def test_featured_versions_need_a_version_list(lists: ListFixture):
    query = (
        f'{{ project(name: "{lists.project.name}") {{ '
        f'entityList(id: "{lists.list_id}") {{ '
        'items(featuredOnly: ["latest"]) { edges { entityId } } } } }'
    )
    response = lists.api.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    errors = [e["message"] for e in response.json().get("errors") or []]
    assert errors == ["featuredOnly is supported for version lists"]

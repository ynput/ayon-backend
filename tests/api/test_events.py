"""Events GraphQL query (/graphql events)."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from .conftest import GraphQL

PAYLOAD = {"b": [1, 2, {"c": None}], "a": "value"}

NODE_FIELDS = """
    id hash topic project user sender dependsOn status retries
    description summary createdAt updatedAt data
"""


def dispatch(api: httpx.Client, **data: Any) -> str:
    response = api.post(
        "/api/events",
        json={"topic": "apitest.events", "description": "API test", **data},
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.fixture(scope="module")
def event_ids(api: httpx.Client) -> Iterator[tuple[str, str]]:
    """IDs of an event with a payload and an event without one."""
    ids = (
        dispatch(api, summary={"key": "value"}, payload=PAYLOAD),
        dispatch(api),
    )
    yield ids
    for event_id in ids:
        api.delete(f"/api/events/{event_id}")


def query_nodes(
    graphql: GraphQL, ids: tuple[str, ...], node: str
) -> list[dict[str, Any]]:
    ids_arg = ", ".join(f'"{i}"' for i in ids)
    query = f"{{ events(ids: [{ids_arg}]) {{ edges {{ node {node} }} }} }}"
    if "...EventPayload" in node:
        query += " fragment EventPayload on EventNode { payload }"
    edges = graphql(query)["events"]["edges"]
    nodes = {edge["node"]["id"]: edge["node"] for edge in edges}
    return [nodes[i] for i in ids]


def test_event_fields_without_payload(
    graphql: GraphQL, event_ids: tuple[str, str]
) -> None:
    """All other fields resolve when the payload is not requested."""
    node = query_nodes(graphql, event_ids[:1], f"{{ {NODE_FIELDS} }}")[0]
    assert "payload" not in node
    assert node["topic"] == "apitest.events"
    assert node["description"] == "API test"
    assert json.loads(node["summary"]) == {"key": "value"}
    assert node["status"] == "finished"
    assert node["createdAt"] and node["updatedAt"]


@pytest.mark.parametrize(
    "selection",
    [
        "{ id payload }",
        "{ id body: payload }",
        "{ id ... on EventNode { payload } }",
        "{ id ...EventPayload }",
    ],
)
def test_event_payload_when_requested(
    graphql: GraphQL, event_ids: tuple[str, str], selection: str
) -> None:
    """The payload is returned when requested, also aliased or in a fragment."""
    with_payload, without_payload = query_nodes(graphql, event_ids, selection)
    key = "body" if "body:" in selection else "payload"
    assert json.loads(with_payload[key]) == PAYLOAD
    assert without_payload[key] is None


@pytest.mark.parametrize(
    "topics",
    [["apitest.events"], ["apitest.*"], ["apitest.events", "apitest.other"]],
)
def test_events_by_topic(
    graphql: GraphQL, event_ids: tuple[str, str], topics: list[str]
) -> None:
    """Events are found by exact topics and wildcards, other filters still apply."""
    nodes = "edges { node { id } }"
    query = f"{{ events(topics: {json.dumps(topics)}, last: 10) {{ {nodes} }} }}"
    found = {edge["node"]["id"] for edge in graphql(query)["events"]["edges"]}
    assert set(event_ids) <= found

    query = query.replace(", last:", ', users: ["apitest_nobody"], last:')
    assert not graphql(query)["events"]["edges"]


def test_events_topic_underscore_is_literal(
    graphql: GraphQL, event_ids: tuple[str, str]
) -> None:
    """An underscore in a topic is not a LIKE wildcard."""
    query = '{ events(topics: ["apitest_events"], last: 10) { edges { node { id } } } }'
    found = {edge["node"]["id"] for edge in graphql(query)["events"]["edges"]}
    assert not found & set(event_ids)

"""Plain graphql-core resolvers of the attribute fields (see plain_resolvers)."""

import json
from types import SimpleNamespace
from typing import Any

import strawberry
from graphql import GraphQLObjectType

from ayon_server.graphql import router as graphql_router
from ayon_server.graphql.legacy_attrib import LegacyAttribSelection
from ayon_server.graphql.nodes.common import (
    AttribFields,
    _resolve_all_attrib,
    _resolve_attrib,
)
from ayon_server.graphql.nodes.entity_list import (
    EntityListItemEdge,
    _resolve_item_attrib,
    _resolve_item_entity_attrib,
    _resolve_item_own_attrib,
)
from ayon_server.graphql.plain_resolvers import install_plain_resolvers

DATA = {"fps": 25.0, "resolutionWidth": 1920, "description": "hello"}


@strawberry.type
class FakeNode(AttribFields):
    name: str = "a"
    entity_type: strawberry.Private[str] = "folder"

    def processed_attrib(self) -> dict[str, Any]:
        return self._attrib


@strawberry.type
class FakeQuery:
    @strawberry.field
    def nodes(self) -> list[FakeNode]:
        return [FakeNode(_attrib=dict(DATA), _user=None)]  # type: ignore[arg-type]


def fake_schema() -> strawberry.Schema:
    schema = strawberry.Schema(query=FakeQuery, extensions=[LegacyAttribSelection])
    assert install_plain_resolvers(schema._schema) == 2
    return schema


def query_node(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    result = fake_schema().execute_sync(query, variable_values=variables)
    assert not result.errors, result.errors
    assert result.data
    return result.data["nodes"][0]


def test_attribute_fields_of_the_schema_use_plain_resolvers():
    graphql_schema = graphql_router.schema._schema

    def resolver(type_name: str, field_name: str):
        graphql_type = graphql_schema.type_map[type_name]
        assert isinstance(graphql_type, GraphQLObjectType)
        return graphql_type.fields[field_name].resolve

    for type_name in (
        "ProjectNode",
        "UserNode",
        "FolderNode",
        "TaskNode",
        "ProductNode",
        "VersionNode",
        "RepresentationNode",
        "WorkfileNode",
    ):
        assert resolver(type_name, "attrib") is _resolve_attrib
        assert resolver(type_name, "allAttrib") is _resolve_all_attrib
    assert resolver("EntityListItemEdge", "attrib") is _resolve_item_attrib
    assert resolver("EntityListItemEdge", "itemAttrib") is _resolve_item_own_attrib
    assert resolver("EntityListItemEdge", "entityAttrib") is _resolve_item_entity_attrib


def test_attrib_returns_all_values():
    assert query_node("{ nodes { attrib } }")["attrib"] == DATA


def test_attrib_returns_the_given_names():
    node = query_node('{ nodes { attrib(names: ["fps", "unknown"]) } }')
    assert node["attrib"] == {"fps": 25.0, "unknown": None}


def test_attrib_takes_names_from_variables():
    query = "query Q($names: [String!]) { nodes { a: attrib(names: $names) } }"
    assert query_node(query, {"names": ["description"]})["a"] == {
        "description": "hello"
    }
    # an unset variable means all attributes
    assert query_node(query)["a"] == DATA


def test_attrib_keeps_the_legacy_selection():
    node = query_node("{ nodes { attrib { __typename rate: fps } } }")
    assert node["attrib"] == {"__typename": "FolderAttribType", "rate": 25.0}


def test_all_attrib_is_a_json_string():
    assert json.loads(query_node("{ nodes { allAttrib } }")["allAttrib"]) == DATA


def list_item(attrib: dict[str, Any], own: list[str], entity: dict[str, Any]):
    return SimpleNamespace(
        entity_type="version",
        processed_attrib=lambda: attrib,
        own_attrib_names=lambda: own,
        _entity_values=lambda with_item_values: entity,
    )


def test_list_item_attrib_returns_only_the_item_values():
    item = list_item(
        attrib={"fps": 24.0, "comment": "x", "priority": "high"},
        own=["fps", "comment"],
        entity={"fps": 25.0, "priority": "high"},
    )
    assert _resolve_item_own_attrib(item, None) == {"fps": 24.0, "comment": "x"}
    # names the item doesn't set are left out
    assert _resolve_item_own_attrib(item, None, ["fps", "priority"]) == {"fps": 24.0}
    assert _resolve_item_entity_attrib(item, None, ["fps", "unknown"]) == {
        "fps": 25.0,
        "unknown": None,
    }


def test_list_item_edge_keeps_the_strawberry_methods():
    # the declared methods give the same values as the plain resolvers
    item = list_item({"fps": 24.0}, ["fps"], {"fps": 25.0})
    assert EntityListItemEdge.item_attrib(item, names=None) == {"fps": 24.0}  # type: ignore[arg-type]
    assert EntityListItemEdge.entity_attrib(item, names=["fps"]) == {"fps": 25.0}  # type: ignore[arg-type]

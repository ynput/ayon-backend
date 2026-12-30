"""Plain graphql-core resolvers of the attribute fields (see plain_resolvers)."""

import json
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

"""FieldInfo lists the fields a query selects, so resolvers only query those."""

from typing import Any

import pytest
import strawberry
from strawberry.types import Info

from ayon_server.graphql.resolvers.common import FieldInfo


@strawberry.type
class Comment:
    body: str


@strawberry.type
class Version:
    id: str
    has_reviewables: bool

    @strawberry.field
    def latest_comments(self, last: int = 5) -> list[Comment]:
        return []


selected: list[FieldInfo] = []


@strawberry.type
class Query:
    @strawberry.field
    def version(self, info: Info) -> Version:
        selected.append(FieldInfo(info, ["version"]))
        return Version(id="v", has_reviewables=False)


schema = strawberry.Schema(query=Query)


def fields(query: str, **variables: Any) -> FieldInfo:
    """Run the query, return the FieldInfo of its `version` field."""
    selected.clear()
    result = schema.execute_sync(query, variable_values=variables)
    assert result.errors is None, result.errors
    (field_info,) = selected
    return field_info


@pytest.mark.parametrize("show", [True, False])
def test_include(show: bool):
    query = """
        query Q($show: Boolean!) {
            version { id latestComments @include(if: $show) { body } }
        }
    """
    selected_fields = fields(query, show=show)
    assert "id" in selected_fields
    assert ("latestComments.body" in selected_fields) is show


@pytest.mark.parametrize("skip", [True, False])
def test_skip(skip: bool):
    query = """
        query Q($skip: Boolean!) {
            version { id hasReviewables @skip(if: $skip) }
        }
    """
    assert ("hasReviewables" in fields(query, skip=skip)) is not skip


@pytest.mark.parametrize("show", [True, False])
def test_include_in_named_fragment(show: bool):
    query = """
        query Q($show: Boolean!) { version { ...VersionFields } }
        fragment VersionFields on Version {
            id
            latestComments @include(if: $show) { body }
        }
    """
    assert fields(query, show=show).any_endswith("latestComments") is show


@pytest.mark.parametrize("show", [True, False])
def test_include_on_fragment(show: bool):
    query = """
        query Q($show: Boolean!) {
            version {
                id
                ... on Version @include(if: $show) { hasReviewables }
            }
        }
    """
    assert fields(query, show=show).any_endswith("hasReviewables") is show


def test_skipped_on_one_path_selected_on_another():
    query = """
        query Q {
            version {
                hasReviewables @skip(if: true)
                ... on Version { hasReviewables }
            }
        }
    """
    assert fields(query).any_endswith("hasReviewables")


def test_find_field_returns_arguments():
    query = "query Q($last: Int!) { version { latestComments(last: $last) { body } } }"
    field = fields(query, last=3).find_field("latestComments")
    assert field is not None
    assert field.arguments == {"last": 3}


def test_find_field_nested():
    query = "query Q { version { latestComments { body } } }"
    assert fields(query).find_field("body") is not None


def test_find_field_not_selected():
    assert fields("query Q { version { id } }").find_field("latestComments") is None


@pytest.mark.parametrize("show", [True, False])
def test_find_field_include(show: bool):
    query = """
        query Q($show: Boolean!) {
            version { id latestComments @include(if: $show) { body } }
        }
    """
    selected_fields = fields(query, show=show)
    assert (selected_fields.find_field("latestComments") is not None) is show
    assert (selected_fields.find_field("body") is not None) is show


@pytest.mark.parametrize("skip", [True, False])
def test_find_field_skip(skip: bool):
    query = """
        query Q($skip: Boolean!) {
            version { id hasReviewables @skip(if: $skip) }
        }
    """
    assert (fields(query, skip=skip).find_field("hasReviewables") is None) is skip

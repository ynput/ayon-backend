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
    latest_comments: list[Comment]
    has_reviewables: bool


selected: list[FieldInfo] = []


@strawberry.type
class Query:
    @strawberry.field
    def version(self, info: Info) -> Version:
        selected.append(FieldInfo(info, ["version"]))
        return Version(id="v", latest_comments=[], has_reviewables=False)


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

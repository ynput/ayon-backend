"""FieldInfo lists the fields a query selects, so resolvers only query those."""

from types import SimpleNamespace
from typing import Any

from strawberry.types.nodes import SelectedField

from ayon_server.graphql.resolvers.common import FieldInfo


def field(name: str, *selections: Any, **directives: Any) -> SelectedField:
    return SelectedField(
        name=name,
        directives=directives,
        arguments={},
        selections=list(selections),
    )


def selected(*nodes: SelectedField) -> FieldInfo:
    info = SimpleNamespace(
        selected_fields=[field("versions", field("edges", field("node", *nodes)))]
    )
    return FieldInfo(info, ["versions.edges.node"])  # type: ignore[arg-type]


def test_selected_fields():
    fields = selected(field("id"), field("product", field("name")))
    assert "id" in fields
    assert "product.name" in fields


def test_include_false_is_not_selected():
    fields = selected(
        field("id"),
        field("latestComments", field("body"), include={"if": False}),
    )
    assert not fields.any_endswith("latestComments")
    assert "latestComments.body" not in fields


def test_skip_true_is_not_selected():
    fields = selected(field("id"), field("hasReviewables", skip={"if": True}))
    assert "hasReviewables" not in fields


def test_kept_by_directives():
    fields = selected(
        field("latestComments", include={"if": True}),
        field("hasReviewables", skip={"if": False}),
    )
    assert "latestComments" in fields
    assert "hasReviewables" in fields

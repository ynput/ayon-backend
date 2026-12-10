"""Backward paging guidance is discoverable through schema introspection."""

from ayon_server.graphql import schema


def test_backward_paging_descriptions():
    result = schema.execute_sync(
        '{ __type(name: "ProjectNode") { fields { name args { name description } } } '
        'pageInfo: __type(name: "PageInfo") { description } }',
        context_value={},
    )
    assert not result.errors
    fields = {field["name"]: field for field in result.data["__type"]["fields"]}
    arguments = {
        arg["name"]: arg["description"] for arg in fields["activities"]["args"]
    }
    for name in ("last", "before"):
        assert "endCursor" in arguments[name]
        assert "startCursor" in arguments[name]
    assert "reverse" in arguments["last"]
    assert "endCursor" in result.data["pageInfo"]["description"]

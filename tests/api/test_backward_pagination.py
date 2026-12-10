"""AYON returns `last` pages in reverse order; continue from endCursor."""

import json

from .conftest import GraphQL, TempProject


def test_backward_pages_continue_from_end_cursor(
    temp_project: TempProject, graphql: GraphQL
):
    project = temp_project
    names = [f"paging{i}" for i in range(5)]
    for name in names:
        project.create("folder", name=name, folderType=project.folder_types[0])

    def page(before: str | None = None):
        return graphql(
            f'{{ project(name: "{project.name}") {{ '
            f'folders(last: 2, before: {json.dumps(before)}, sortBy: "name") {{ '
            "edges { cursor node { name } } "
            "pageInfo { startCursor endCursor hasPreviousPage } } } }"
        )["project"]["folders"]

    first = page()
    assert [edge["node"]["name"] for edge in first["edges"]] == names[-1:-3:-1]
    assert first["pageInfo"]["startCursor"] == first["edges"][0]["cursor"]
    assert first["pageInfo"]["endCursor"] == first["edges"][-1]["cursor"]

    # Relay-style before:startCursor repeats the preceding page's second row.
    overlapping = page(first["pageInfo"]["startCursor"])
    assert overlapping["edges"][0]["node"]["name"] == names[-2]

    received = []
    current = first
    for _ in range(4):
        received.extend(edge["node"]["name"] for edge in current["edges"])
        if not current["pageInfo"]["hasPreviousPage"]:
            break
        current = page(current["pageInfo"]["endCursor"])
    else:
        raise AssertionError("Backward paging did not terminate")
    assert received == names[::-1]

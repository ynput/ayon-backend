import pytest

from ayon_server.graphql.resolvers import common
from ayon_server.graphql.resolvers.common import folder_subtree_condition

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def condition(monkeypatch: pytest.MonkeyPatch, paths: list[str]) -> str:
    async def fetch(query: str, *args: object) -> list[dict[str, str]]:
        return [{"path": path} for path in paths]

    monkeypatch.setattr(common.Postgres, "fetch", fetch)
    return await folder_subtree_condition("test", ["0" * 32], "ex.path")


async def test_no_folders_match_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await condition(monkeypatch, []) == "FALSE"


async def test_descendants_of_requested_folders_are_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ["a/b/c", "a-b", "a", "a/b", "ab/c", "a-b/c", "a"]
    assert await condition(monkeypatch, paths) == (
        "(ex.path = 'a' OR starts_with(ex.path, 'a/')"
        " OR ex.path = 'a-b' OR starts_with(ex.path, 'a-b/')"
        " OR ex.path = 'ab/c' OR starts_with(ex.path, 'ab/c/'))"
    )


async def test_quotes_are_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await condition(monkeypatch, ["it's"]) == (
        "(ex.path = 'it''s' OR starts_with(ex.path, 'it''s/'))"
    )

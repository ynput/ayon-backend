"""Addons are notified when the bundles using them change."""

from typing import Any

import pytest

from ayon_server.addons import activation
from ayon_server.addons.library import AddonLibrary
from ayon_server.exceptions import NotFoundException

pytestmark = pytest.mark.anyio

Call = tuple[str, list[str]]


class Bundles:
    """Fake bundles ({variant: version of the addon}) and recorded hook calls"""

    def __init__(self) -> None:
        self.versions: dict[str, str | None] = {}
        self.calls: list[Call] = []
        self.failing: set[str] = set()

    async def sync(self, **versions: str | None) -> list[Call]:
        self.versions = dict(versions)
        self.calls.clear()
        await activation.sync_addon_activation()
        return list(self.calls)


@pytest.fixture
def bundles(monkeypatch: pytest.MonkeyPatch) -> Bundles:
    result = Bundles()

    class FakeAddon:
        def __init__(self, version: str) -> None:
            self.version = version

        async def on_bundle_status_change(self, variants: list[str]) -> None:
            result.calls.append((self.version, variants))
            if self.version in result.failing:
                raise RuntimeError("boom")

    class FakeLibrary:
        async def get_active_versions(self) -> dict[str, Any]:
            return {"foo": result.versions}

    def addon(name: str, version: str) -> FakeAddon:
        if version == "missing":
            raise NotFoundException()
        return FakeAddon(version)

    monkeypatch.setattr(AddonLibrary, "getinstance", lambda: FakeLibrary())
    monkeypatch.setattr(AddonLibrary, "addon", addon)
    monkeypatch.setattr(activation, "_state", {})
    monkeypatch.setattr(activation, "_failing", set())
    return result


async def test_variants(bundles: Bundles) -> None:
    assert await bundles.sync(staging="1.0.0") == [("1.0.0", ["staging"])]
    assert await bundles.sync(staging="1.0.0") == []
    # Dev bundles are variants too, their order does not matter
    everywhere = {"staging": "1.0.0", "production": "1.0.0", "dev": "1.0.0"}
    assert await bundles.sync(**everywhere) == [
        ("1.0.0", ["dev", "production", "staging"])
    ]
    assert await bundles.sync(**dict(reversed(everywhere.items()))) == []
    assert await bundles.sync(production=None) == [("1.0.0", [])]
    assert await bundles.sync(production="missing") == []


@pytest.mark.parametrize(
    "old,new",
    [("1.0.0", "1.1.0"), ("1.1.0", "1.0.0"), ("1.9.0", "1.10.0")],
)
async def test_replaced_version_is_called_first(
    bundles: Bundles, old: str, new: str
) -> None:
    await bundles.sync(production=old)
    assert await bundles.sync(production=new) == [(old, []), (new, ["production"])]

    # The old version stays in staging
    await bundles.sync(production=old, staging=old)
    assert await bundles.sync(production=new, staging=old) == [
        (old, ["staging"]),
        (new, ["production"]),
    ]


async def test_production_is_called_last_on_startup(bundles: Bundles) -> None:
    activation._state = {("foo", v): None for v in ("1.0.0", "1.1.0", "1.2.0")}
    assert await bundles.sync(production="1.0.0", staging="1.1.0") == [
        ("1.2.0", []),
        ("1.1.0", ["staging"]),
        ("1.0.0", ["production"]),
    ]


async def test_failed_hook_is_retried_and_logged_once(
    bundles: Bundles, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(activation, "log_traceback", logged.append)
    expected = [("1.0.0", ["production"])]

    bundles.failing.add("1.0.0")
    assert await bundles.sync(production="1.0.0") == expected
    assert await bundles.sync(production="1.0.0") == expected
    assert len(logged) == 1

    bundles.failing.clear()
    assert await bundles.sync(production="1.0.0") == expected
    assert await bundles.sync(production="1.0.0") == []

    # A failure after a success is logged again
    bundles.failing.add("1.0.0")
    await bundles.sync()
    assert len(logged) == 2

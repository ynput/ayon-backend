"""Pinning settings overrides: only fields in scope of the level are stored."""

import asyncio
import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from api.addons import common
from ayon_server.addons import AddonLibrary
from ayon_server.settings import BaseSettingsModel, SettingsField, apply_overrides


class Mixed(BaseSettingsModel):
    both: str = "both"
    studio: str = SettingsField("studio", scope=["studio"])


class Group(Mixed):
    _isGroup = True


class StudioOnly(BaseSettingsModel):
    studio: str = SettingsField("studio", scope=["studio"])


class StudioOnlyGroup(StudioOnly):
    _isGroup = True


class Child(BaseSettingsModel):
    value: str = "value"  # inherits the scope of its parent


class Settings(BaseSettingsModel):
    items: list[str] = SettingsField(default_factory=lambda: ["a"])
    branch: Mixed = SettingsField(default_factory=Mixed)
    group: Group = SettingsField(default_factory=Group)
    studio_leaves: StudioOnly = SettingsField(default_factory=StudioOnly)
    studio_group: StudioOnlyGroup = SettingsField(default_factory=StudioOnlyGroup)
    studio_branch: Child = SettingsField(default_factory=Child, scope=["studio"])
    everywhere: Child = SettingsField(
        default_factory=Child, scope=["studio", "project", "site"]
    )
    hidden: str = SettingsField("hidden", scope=[])


ALL_STUDIO = {
    "items": ["a"],
    "branch": {"both": "both", "studio": "studio"},
    "group": {"both": "both", "studio": "studio"},
    "studio_leaves": {"studio": "studio"},
    "studio_group": {"studio": "studio"},
    "studio_branch": {"value": "value"},
    "everywhere": {"value": "value"},
}
ALL_PROJECT = {
    "items": ["a"],
    "branch": {"both": "both"},
    "group": {"both": "both"},
    "everywhere": {"value": "value"},
}


def pin(
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    path: list[str],
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Pin the path, return the stored overrides (None if nothing was stored)."""
    overrides = overrides or {}
    settings = apply_overrides(Settings(), copy.deepcopy(overrides))
    get_overrides = AsyncMock(return_value=copy.deepcopy(overrides))
    get_settings = AsyncMock(return_value=settings)
    addon = SimpleNamespace(
        **{f"get_{k}_overrides": get_overrides for k in ("studio", "project")},
        **{f"get_{k}_settings": get_settings for k in ("studio", "project")},
        get_project_site_overrides=get_overrides,
        get_project_site_settings=get_settings,
    )
    store = AsyncMock()
    monkeypatch.setattr(AddonLibrary, "addon", lambda *_: addon)
    monkeypatch.setattr(common, "set_addon_settings", store)

    if level == "site":
        coro = common.pin_site_override("a", "1.0.0", "demo", "site", "user", path)
    else:
        project_name = "demo" if level == "project" else None
        coro = common.pin_override("a", "1.0.0", path, project_name=project_name)
    asyncio.run(coro)
    return store.call_args.args[2] if store.called else None


@pytest.mark.parametrize(
    "level,path,expected",
    [
        ("studio", [], ALL_STUDIO),
        ("project", [], ALL_PROJECT),
        ("site", [], {"everywhere": {"value": "value"}}),
        ("site", ["everywhere", "value"], {"everywhere": {"value": "value"}}),
        ("site", ["branch"], None),
        ("project", ["items"], {"items": ["a"]}),
        ("project", ["items", "0"], {"items": ["a"]}),
        ("project", ["branch"], {"branch": {"both": "both"}}),
        ("project", ["branch", "both"], {"branch": {"both": "both"}}),
        ("project", ["branch", "studio"], None),
        ("project", ["studio_leaves"], None),
        ("project", ["studio_branch", "value"], None),
        ("studio", ["hidden"], None),
        # A group is pinned as a whole, without the fields out of scope
        ("studio", ["group", "both"], {"group": ALL_STUDIO["group"]}),
        ("project", ["group"], {"group": {"both": "both"}}),
        ("project", ["group", "both"], {"group": {"both": "both"}}),
        ("project", ["studio_group"], None),
    ],
)
def test_pin_scope(
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    path: list[str],
    expected: dict[str, Any] | None,
) -> None:
    assert pin(monkeypatch, level, path) == expected


def test_pin_keeps_existing_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = {"items": ["b"], "branch": {"studio": "old"}}
    assert pin(monkeypatch, "project", ["branch"], existing) == {
        "items": ["b"],
        "branch": {"studio": "old", "both": "both"},
    }
    # Already pinned: nothing to store
    assert pin(monkeypatch, "project", ["items"], existing) is None


def test_pin_malformed_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    # Kept when nothing is pinned, replaced otherwise
    existing = {"studio_leaves": "bad", "branch": "bad"}
    assert pin(monkeypatch, "project", ["studio_leaves"], existing) is None
    assert pin(monkeypatch, "project", ["branch", "studio"], existing) is None
    assert pin(monkeypatch, "project", ["branch"], existing) == {
        "studio_leaves": "bad",
        "branch": {"both": "both"},
    }


@pytest.mark.parametrize("path", [["nope"], ["branch", "nope"]])
def test_pin_unknown_path(monkeypatch: pytest.MonkeyPatch, path: list[str]) -> None:
    with pytest.raises(KeyError):
        pin(monkeypatch, "project", path)

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.addons.common import get_settings_source_addon
from api.addons.studio_settings import get_addon_settings_versions
from ayon_server.addons import AddonLibrary
from ayon_server.exceptions import NotFoundException
from ayon_server.lib.postgres import Postgres


def test_uninstalled_settings_source(monkeypatch: pytest.MonkeyPatch) -> None:
    target = SimpleNamespace(version="1.4.10")
    definition = SimpleNamespace(versions={target.version: target})
    library = SimpleNamespace(data={"applications": definition})
    monkeypatch.setattr(AddonLibrary, "_instance", library)
    fetchrow = AsyncMock(return_value=(1,))
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)

    def get_source(*args, **kwargs):
        return asyncio.run(get_settings_source_addon("applications", *args, **kwargs))

    source = get_source("1.4.6", "1.4.10")
    assert source.version == "1.4.6"
    assert target.version == "1.4.10"
    assert get_source("1.4.10") is target
    with pytest.raises(NotFoundException):
        get_source("1.4.6")
    with pytest.raises(NotFoundException):
        get_source("1.4.6", "1.4.9")

    # nothing stored for the missing version
    fetchrow.return_value = None
    with pytest.raises(NotFoundException):
        get_source("9.9.9", "1.4.10")
    with pytest.raises(NotFoundException):
        get_source("9.9.9", "1.4.10", project_name="demo")
    assert "project_demo.settings" in fetchrow.call_args.args[0]
    assert get_source("9.9.9", "1.4.10", require_stored=False).version == "9.9.9"
    assert get_source("1.4.10") is target


def test_settings_versions_variant(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = AsyncMock(return_value=[{"addon_version": "1.4.6"}])
    monkeypatch.setattr(Postgres, "fetch", fetch)
    user = SimpleNamespace(is_manager=True)

    def get_versions(variant):
        res = asyncio.run(
            get_addon_settings_versions("applications", user, "demo", variant)
        )
        assert res.versions == ["1.4.6"]
        return fetch.call_args.args

    query, *args = get_versions("staging")
    assert query.count("variant = $2") == 2  # studio and project
    assert args == ["applications", "staging"]

    query, *args = get_versions(None)
    assert "variant" not in query
    assert args == ["applications"]

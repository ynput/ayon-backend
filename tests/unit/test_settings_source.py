from types import SimpleNamespace

import pytest

from api.addons.common import get_settings_source_addon
from ayon_server.addons import AddonLibrary
from ayon_server.exceptions import NotFoundException


def test_uninstalled_settings_source(monkeypatch: pytest.MonkeyPatch) -> None:
    target = SimpleNamespace(version="1.4.10")
    definition = SimpleNamespace(versions={target.version: target})
    library = SimpleNamespace(data={"applications": definition})
    monkeypatch.setattr(AddonLibrary, "_instance", library)

    source = get_settings_source_addon("applications", "1.4.6", "1.4.10")
    assert source.version == "1.4.6"
    assert target.version == "1.4.10"
    assert get_settings_source_addon("applications", "1.4.10") is target
    with pytest.raises(NotFoundException):
        get_settings_source_addon("applications", "1.4.6")
    with pytest.raises(NotFoundException):
        get_settings_source_addon("applications", "1.4.6", "1.4.9")

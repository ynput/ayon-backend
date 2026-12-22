"""Reading stored settings of an addon version that is not installed."""

from unittest.mock import patch

import pytest

from api.addons import common
from ayon_server.exceptions import NotFoundException


class FakeAddon:
    def __init__(self, name, version):
        self.name, self.version = name, version


def make_lib(installed):
    def addon(name, version):
        return installed.get((name, version))

    return addon


def test_installed_source_is_returned():
    a = FakeAddon("cinema4d", "0.2.0")
    with patch.object(
        common.AddonLibrary, "addon", make_lib({("cinema4d", "0.2.0"): a})
    ):
        assert common.get_settings_source_addon("cinema4d", "0.2.0", "0.2.2") is a


def test_missing_source_read_as_installed_target():
    t = FakeAddon("cinema4d", "0.2.2")
    with patch.object(
        common.AddonLibrary, "addon", make_lib({("cinema4d", "0.2.2"): t})
    ):
        s = common.get_settings_source_addon("cinema4d", "0.1.0", "0.2.2")
        assert s is not t and s.version == "0.1.0" and t.version == "0.2.2"


def test_missing_source_without_target_is_404():
    with patch.object(common.AddonLibrary, "addon", make_lib({})):
        with pytest.raises(NotFoundException):
            common.get_settings_source_addon("cinema4d", "0.1.0", None)
        with pytest.raises(NotFoundException):
            common.get_settings_source_addon("cinema4d", "0.1.0", "0.2.2")

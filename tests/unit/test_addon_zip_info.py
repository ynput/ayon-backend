"""The AYON server version requirement of an uploaded addon is checked."""

import zipfile
from pathlib import Path

import pytest

from ayon_server.installer import addons
from ayon_server.installer.addons import UnsupportedAddonException, get_addon_zip_info
from ayon_server.utils.semver import is_compatible_version


def test_is_compatible_version() -> None:
    assert is_compatible_version("1.5.0", ">=1.0.0,<2.0.0")
    assert not is_compatible_version("2.0.0", ">=1.0.0,<2.0.0")


def make_zip(path: Path, package_py: str) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("package.py", "name = 'foo'\nversion = '1.0.0'\n" + package_py)
    return str(path)


@pytest.mark.parametrize(
    "package_py",
    [
        "",
        "ayon_server_version = '>=1.14.0,<2.0.0'\n",
        "ayon_version = '>=1.0.0'\n",
        # not semver: cannot be checked, accepted as before
        "ayon_server_version = '>=1.17'\n",
    ],
)
def test_compatible_addon_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package_py: str
) -> None:
    monkeypatch.setattr(addons, "ayon_version", "1.17.0")
    zip_info = get_addon_zip_info(make_zip(tmp_path / "a.zip", package_py))
    assert (zip_info.name, zip_info.version) == ("foo", "1.0.0")


@pytest.mark.parametrize(
    "package_py",
    [
        "ayon_server_version = '>=2.0.0'\n",
        "ayon_server_version = '>=1.0.0,<1.17.0'\n",
        "ayon_version = '>=2.0.0'\n",
    ],
)
def test_incompatible_addon_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package_py: str
) -> None:
    monkeypatch.setattr(addons, "ayon_version", "1.17.0")
    with pytest.raises(UnsupportedAddonException):
        get_addon_zip_info(make_zip(tmp_path / "a.zip", package_py))

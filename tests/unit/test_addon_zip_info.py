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


# name and version of the addon in each manifest format
HEADERS = {
    "package.py": "name = 'foo'\nversion = '1.0.0'\n",
    "package.yaml": "name: foo\nversion: 1.0.0\n",
    "manifest.json": '{"addon_name": "foo", "addon_version": "1.0.0"',
}
FOOTERS = {"manifest.json": "}"}


def make_zip(path: Path, filename: str, extra: str) -> str:
    content = HEADERS[filename] + extra + FOOTERS.get(filename, "")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(filename, content)
    return str(path)


@pytest.mark.parametrize(
    "filename, extra",
    [
        ("package.py", ""),
        ("package.py", "ayon_server_version = '>=1.14.0,<2.0.0'\n"),
        ("package.py", "ayon_version = '>=1.0.0'\n"),
        # not semver: cannot be checked, accepted as before
        ("package.py", "ayon_server_version = '>=1.17'\n"),
        # not a string: cannot be checked, accepted
        ("package.py", "ayon_server_version = ['>=2.0.0']\n"),
        ("package.yaml", ""),
        ("package.yaml", "ayon_version: '>=1.0.3'\n"),
        ("manifest.json", ""),
        ("manifest.json", ', "required_ayon_version": ">=1.0.0"'),
    ],
)
def test_compatible_addon_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, extra: str
) -> None:
    monkeypatch.setattr(addons, "ayon_version", "1.17.0")
    zip_info = get_addon_zip_info(make_zip(tmp_path / "a.zip", filename, extra))
    assert (zip_info.name, zip_info.version) == ("foo", "1.0.0")


@pytest.mark.parametrize(
    "filename, extra",
    [
        ("package.py", "ayon_server_version = '>=2.0.0'\n"),
        ("package.py", "ayon_server_version = '>=1.0.0,<1.17.0'\n"),
        ("package.py", "ayon_version = '>=2.0.0'\n"),
        ("package.yaml", "ayon_version: '>=2.0.0'\n"),
        ("manifest.json", ', "required_ayon_version": ">=2.0.0"'),
    ],
)
def test_incompatible_addon_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, extra: str
) -> None:
    monkeypatch.setattr(addons, "ayon_version", "1.17.0")
    with pytest.raises(UnsupportedAddonException):
        get_addon_zip_info(make_zip(tmp_path / "a.zip", filename, extra))

"""A new addon version is loaded live, a replaced one needs a restart."""

import zipfile
from pathlib import Path
from typing import Any

import pytest

from ayon_server import installer
from ayon_server.addons.library import AddonLibrary
from ayon_server.config import ayonconfig
from ayon_server.installer.addons import AddonZipInfo, unpack_addon_sync

pytestmark = pytest.mark.anyio


def make_zip(path: Path) -> AddonZipInfo:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("addon/package.py", "name = 'foo'\nversion = '1.0.0'\n")
    return AddonZipInfo(name="foo", version="1.0.0", zip_path=str(path))


def test_unpack_reports_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ayonconfig, "addons_dir", str(tmp_path / "addons"))
    assert unpack_addon_sync(make_zip(tmp_path / "a.zip")) is False
    assert unpack_addon_sync(make_zip(tmp_path / "b.zip")) is True
    assert (tmp_path / "addons" / "foo" / "1.0.0" / "package.py").is_file()


def test_unpack_rez(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ayonconfig, "addons_dir", str(tmp_path / "addons"))
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("package.py", "name = 'foo'\nversion = '1.0.0'\n")
        zf.writestr("server/__init__.py", "")
    zip_info = AddonZipInfo(
        name="foo", version="1.0.0", zip_path=str(tmp_path / "a.zip"), is_rez=True
    )
    assert unpack_addon_sync(zip_info) is False
    version_dir = tmp_path / "addons" / "foo" / "1.0.0"
    assert (version_dir / "package.py").is_file()
    assert (version_dir / "server" / "__init__.py").is_file()
    assert [p.name for p in (tmp_path / "addons").iterdir()] == ["foo"]


@pytest.mark.parametrize(
    "replaced, known, hot_load",
    [
        (False, False, True),
        (True, False, False),
        (None, False, False),
        # deleted (or failed) earlier, still in memory
        (False, True, False),
    ],
)
async def test_activate_addon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replaced: bool | None,
    known: bool,
    hot_load: bool,
) -> None:
    dispatched: list[tuple[str, dict[str, Any]]] = []

    async def dispatch(topic: str, **kwargs: Any) -> str:
        dispatched.append((topic, kwargs["summary"]))
        return "id"

    monkeypatch.setattr(installer.EventStream, "dispatch", dispatch)
    monkeypatch.setattr(installer, "get_addons_dir", lambda: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "get_addons_dir", lambda self: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "_instance", None)
    if known:
        AddonLibrary.getinstance().known_dirs.add(str(tmp_path / "foo" / "1.0.0"))

    worker = installer.BackgroundInstaller()
    await worker.activate_addon(AddonZipInfo(name="foo", version="1.0.0"), replaced)

    if hot_load:
        assert dispatched == [("addon.hot_load", {"name": "foo", "version": "1.0.0"})]
        assert not worker.restart_needed
    else:
        assert dispatched == []
        assert worker.restart_needed


async def test_activate_addon_without_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a server (maintenance CLI) the unpacked version is still hot-loaded"""
    dispatched: list[str] = []

    async def dispatch(topic: str, **kwargs: Any) -> str:
        dispatched.append(topic)
        return "id"

    (tmp_path / "foo" / "1.0.0").mkdir(parents=True)
    monkeypatch.setattr(installer.EventStream, "dispatch", dispatch)
    monkeypatch.setattr(installer, "get_addons_dir", lambda: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "get_addons_dir", lambda self: str(tmp_path))
    monkeypatch.setattr(AddonLibrary, "_instance", None)

    worker = installer.BackgroundInstaller()
    await worker.activate_addon(AddonZipInfo(name="foo", version="1.0.0"), False)

    assert dispatched == ["addon.hot_load"]
    assert not worker.restart_needed

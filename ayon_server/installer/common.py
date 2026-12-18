import asyncio
import os
from collections.abc import Generator, Iterable

from ayon_server.exceptions import AyonException
from ayon_server.helpers.platform_tags import (
    PLATFORMS,
    is_compatible_with_platform_tag,
)
from ayon_server.installer.models import BasePackageModel
from ayon_server.utils.json import json_loads


def get_desktop_dir(*args: str, for_writing: bool = True) -> str:
    """Get path to desktop directory.
    If the directory does not exist, create it.
    args: path to the directory relative to the desktop directory
    """
    root = "/storage/desktop"
    directory = os.path.join(root, *args)
    if for_writing:
        try:
            os.makedirs(directory, exist_ok=True)
        except Exception as e:
            raise AyonException(f"Failed to create desktop directory: {e}")
    return directory


def iter_names(directory: str) -> Generator[str]:
    """Iterate over package names in a directory."""

    root = get_desktop_dir(directory, for_writing=False)
    if not os.path.isdir(root):
        return
    for filename in os.listdir(root):
        if not os.path.isfile(os.path.join(root, filename)):
            continue
        if not filename.endswith(".json"):
            continue
        yield filename[:-5]


def _list_dependency_package_manifests() -> dict[str, BasePackageModel]:
    """Load manifests of all dependency packages (filename: manifest)."""

    desktop_dir = get_desktop_dir("dependency_packages", for_writing=False)

    result: dict[str, BasePackageModel] = {}
    for mname in iter_names("dependency_packages"):
        mpath = os.path.join(desktop_dir, mname + ".json")
        with open(mpath) as f:
            try:
                data = json_loads(f.read())
                manifest = BasePackageModel.model_validate(data)
            except Exception:
                continue
        result[manifest.filename] = manifest
    return result


async def list_dependency_package_manifests() -> dict[str, BasePackageModel]:
    """Async wrapper for loading dependency package manifests."""
    return await asyncio.to_thread(_list_dependency_package_manifests)


def get_dependency_package_options(
    manifests: Iterable[BasePackageModel],
) -> dict[str, list[str]]:
    """Return filenames of dependency packages usable for each platform tag.

    Plain platforms (generic fallbacks) list all packages of the platform,
    tags of the existing package variants list compatible packages.
    """
    manifests = list(manifests)
    tags: dict[str, None] = dict.fromkeys(PLATFORMS)
    for manifest in sorted(manifests, key=lambda m: m.platform_tag):
        tags[manifest.platform_tag] = None

    result: dict[str, list[str]] = {}
    for tag in tags:
        result[tag] = sorted(
            (
                manifest.filename
                for manifest in manifests
                if is_compatible_with_platform_tag(
                    tag, manifest.platform, manifest.distro_short, manifest.arch
                )
            ),
            reverse=True,
        )
    return result


async def list_dependency_packages() -> dict[str, list[str]]:
    """List filenames of downloaded dependency packages by platform tag."""
    manifests = await list_dependency_package_manifests()
    return get_dependency_package_options(manifests.values())


def _list_installer_versions() -> list[str]:
    """List all downloaded launcher versions."""

    desktop_dir = get_desktop_dir("installers", for_writing=False)

    result = set()
    for mname in iter_names("installers"):
        mpath = os.path.join(desktop_dir, mname + ".json")
        with open(mpath) as f:
            try:
                data = json_loads(f.read())
            except Exception:
                continue

        version = data.get("version")
        if version:
            result.add(version)

    return sorted(result, reverse=True)


async def list_installer_versions() -> list[str]:
    """Async wrapper for listing installer versions."""
    return await asyncio.to_thread(_list_installer_versions)

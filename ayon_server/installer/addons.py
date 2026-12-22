import asyncio
import json
import os
import shutil
import tarfile
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import aiofiles
import httpx
import yaml
from pydantic import BaseModel

from ayon_server.config import ayonconfig
from ayon_server.events import EventStream
from ayon_server.exceptions import AyonException
from ayon_server.helpers.download import shorten_url_string
from ayon_server.logging import log_traceback, logger
from ayon_server.utils.semver import is_compatible_version
from ayon_server.version import __version__ as ayon_version


class UnsupportedAddonException(AyonException):
    status = 409


class AddonZipInfo(BaseModel):
    name: str
    version: str
    url: str | None = None
    zip_path: str | None = None
    ayon_version: str | None = None
    is_rez: bool = False


def get_addon_info_from_manifest(manifest_data: str) -> AddonZipInfo:
    """Returns the addon name and version from the manifest"""
    manifest = json.loads(manifest_data)
    if not (manifest.get("addon_name") and manifest.get("addon_version")):
        raise UnsupportedAddonException("Addon name or version not found in manifest")
    return AddonZipInfo(
        name=manifest.get("addon_name"),
        version=manifest.get("addon_version"),
        ayon_version=manifest.get("required_ayon_version"),
    )


def get_addon_info_from_package_py(manifest_data: str) -> AddonZipInfo:
    """Returns the addon name and version from the package file

    This will be reimplemented using Rez in the future
    """

    # no. i don't like this either.

    namespace: dict[str, Any] = {}
    try:
        exec(manifest_data, {}, namespace)
    except Exception:
        log_traceback()
        raise UnsupportedAddonException("Error parsing package.py")
    # `ayon_server_version` is the current name, `ayon_version` the older one
    requirement = namespace.get("ayon_server_version") or namespace.get("ayon_version")
    extracted_values = {
        "name": namespace.get("name"),
        "version": namespace.get("version"),
        # not a string: cannot be checked, ignored like an invalid requirement
        "ayon_version": requirement if isinstance(requirement, str) else None,
    }

    # remove None values
    extracted_values = {k: v for k, v in extracted_values.items() if v is not None}

    if "name" not in extracted_values:
        raise UnsupportedAddonException("Addon name not found in package.py")
    if "version" not in extracted_values:
        raise UnsupportedAddonException("Addon version not found in package.py")
    return AddonZipInfo(is_rez=True, **extracted_values)


def get_addon_info_from_package_yaml(manifest_data: str) -> AddonZipInfo:
    manifest = yaml.safe_load(manifest_data)
    if not (manifest.get("name") and manifest.get("version")):
        raise UnsupportedAddonException(
            "Addon name or version not found in package.yaml"
        )

    return AddonZipInfo(
        name=manifest["name"],
        version=manifest["version"],
        is_rez=True,
        ayon_version=manifest.get("ayon_version"),
    )


class AddonArchive:
    """Read-only access to an addon archive (zip or tar, optionally compressed)

    The format is detected from the file content, not from the extension,
    because uploaded and downloaded archives are stored without one.
    """

    def __init__(self, path: str):
        self._zip: zipfile.ZipFile | None = None
        self._tar: tarfile.TarFile | None = None
        # tar first: is_zipfile() is also true for a plain tar that ends with a zip
        if tarfile.is_tarfile(path):
            self._tar = tarfile.open(path, "r:*")
        elif zipfile.is_zipfile(path):
            self._zip = zipfile.ZipFile(path, "r")
        else:
            raise UnsupportedAddonException(
                "Unsupported archive format. Use zip or tar (gz, bz2, xz)"
            )

    def __enter__(self) -> "AddonArchive":
        return self

    def __exit__(self, *args: Any) -> None:
        if self._zip is not None:
            self._zip.close()
        if self._tar is not None:
            self._tar.close()

    def read(self, name: str) -> bytes | None:
        """Return the content of a top-level file, or None if it does not exist"""
        if self._zip is not None:
            if name not in self._zip.namelist():
                return None
            return self._zip.read(name)

        if self._tar is None:
            return None
        # tar archives created with `tar -cf x.tar .` prefix members with "./"
        for member in reversed(self._tar.getmembers()):
            if member.isfile() and member.name.removeprefix("./") == name:
                fileobj = self._tar.extractfile(member)
                return fileobj.read() if fileobj else None
        return None

    def extract_all(self, target_dir: str) -> None:
        if self._zip is not None:
            for member in self._zip.infolist():
                extracted_path = self._zip.extract(member, target_dir)

                # Preserve the file permissions
                original_mode = member.external_attr >> 16
                if original_mode:
                    os.chmod(extracted_path, original_mode)
            return

        assert self._tar is not None
        # "data" filter rejects absolute paths, path traversal, links pointing
        # outside the target and special files, while keeping file permissions
        self._tar.extractall(target_dir, filter="data")


def get_addon_zip_info(path: str) -> AddonZipInfo:
    """Returns the addon name and version from the addon archive"""
    zip_info: AddonZipInfo | None = None
    PARSERS = [
        ("manifest.json", get_addon_info_from_manifest),
        ("package.yaml", get_addon_info_from_package_yaml),
        ("package.yml", get_addon_info_from_package_yaml),
        ("package.py", get_addon_info_from_package_py),
    ]
    with AddonArchive(path) as archive:
        for manifest_name, parser in PARSERS:
            manifest_data = archive.read(manifest_name)
            if manifest_data is not None:
                zip_info = parser(manifest_data.decode("utf-8"))
                break

    # If no manifest was found, raise an exception

    if zip_info is None:
        raise UnsupportedAddonException("Unsupported addon format")

    # If the addon has a required ayon version, check if it's supported

    if zip_info.ayon_version:
        try:
            compatible = is_compatible_version(ayon_version, zip_info.ayon_version)
        except ValueError:
            logger.warning(
                f"Addon {zip_info.name} {zip_info.version} has an invalid "
                f"AYON server version requirement: {zip_info.ayon_version}"
            )
        else:
            if not compatible:
                raise UnsupportedAddonException(
                    f"Addon {zip_info.name} {zip_info.version} requires AYON "
                    f"server {zip_info.ayon_version}, this server is {ayon_version}"
                )

    zip_info.zip_path = path
    return zip_info


def unpack_addon_sync(zip_info: AddonZipInfo) -> bool:
    """Unpack the addon, return True if it replaced an existing version"""
    zip_path = zip_info.zip_path
    assert zip_path is not None, "zip_path is not set"
    addon_root_dir = ayonconfig.addons_dir
    os.makedirs(addon_root_dir, exist_ok=True)
    target_dir = os.path.join(addon_root_dir, zip_info.name, zip_info.version)

    # Hidden, so the addon scans skip it. In the addons root, so the final
    # move is an atomic rename and a version never appears half-copied.
    with tempfile.TemporaryDirectory(dir=addon_root_dir, prefix=".") as tmpdirname:
        extracted_dir = os.path.join(tmpdirname, "addon")
        with AddonArchive(zip_path) as archive:
            # rez packages don't have the 'addon' directory
            archive.extract_all(extracted_dir if zip_info.is_rez else tmpdirname)

        replaced = os.path.isdir(target_dir)
        if replaced:
            logger.info(f"Removing existing addon {zip_info.name} {zip_info.version}")
            shutil.rmtree(target_dir)

        os.makedirs(os.path.dirname(target_dir), exist_ok=True)
        shutil.move(extracted_dir, target_dir)
    return replaced


async def unpack_addon(event_id: str, zip_info: AddonZipInfo) -> bool | None:
    """Unpack the addon from the zip file and install it

    Returns True if it replaced an existing version, None if it failed.

    Unpacking is done in a separate thread to avoid blocking the main thread
    (unzipping is a synchronous operation and it is also cpu-bound)

    After the addon is unpacked, the event is finalized and the zip file is removed.
    """
    zip_path = zip_info.zip_path
    assert zip_path is not None, "zip_path is not set"

    await EventStream.update(
        event_id,
        description=f"Unpacking addon {zip_info.name} {zip_info.version}",
        status="in_progress",
        sender="background-installer",
        sender_type="system",
    )

    loop = asyncio.get_event_loop()

    try:
        with ThreadPoolExecutor() as executor:
            task = loop.run_in_executor(executor, unpack_addon_sync, zip_info)
            (replaced,) = await asyncio.gather(task)
    except Exception as e:
        logger.error(f"Error while unpacking addon: {e}")
        await EventStream.update(
            event_id,
            description=f"Error while unpacking addon: {e}",
            status="failed",
            sender="background-installer",
            sender_type="system",
        )
        return None
    finally:
        try:
            os.remove(zip_path)
        except Exception as e:
            logger.error(f"Error while removing zip file: {e}")

    await EventStream.update(
        event_id,
        description=f"Addon {zip_info.name} {zip_info.version} installed",
        status="finished",
        sender="background-installer",
        sender_type="system",
    )
    return replaced


async def install_addon_from_url(event_id: str, url: str) -> tuple[AddonZipInfo, bool]:
    """Download and install the addon, return it and whether it replaced one"""

    log_url = shorten_url_string(url, 50)

    await EventStream.update(
        event_id,
        description=f"Downloading addon from URL {log_url}",
        status="in_progress",
        sender="background-installer",
        sender_type="system",
    )

    # Download the zip file
    # we do not use download_file() here because using NamedTemporaryFile
    # is much more convenient than manually creating a temporary file

    file_size = 0
    last_time = 0.0

    i = 0
    with tempfile.NamedTemporaryFile(dir=ayonconfig.addons_dir) as temporary_file:
        zip_path = temporary_file.name
        async with httpx.AsyncClient(
            timeout=ayonconfig.http_timeout, follow_redirects=True
        ) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise Exception(
                        f"Failed to download file: Error {response.status_code}"
                    )
                file_size = int(response.headers.get("content-length", 0))
                async with aiofiles.open(zip_path, "wb") as f:
                    async for chunk in response.aiter_bytes():
                        await f.write(chunk)
                        i += len(chunk)

                        if file_size and (time.time() - last_time > 1):
                            percent = int(i / file_size * 100)
                            await EventStream.update(
                                event_id,
                                progress=int(percent / 2),
                                store=False,
                                sender="background-installer",
                                sender_type="system",
                            )
                            last_time = time.time()

        # Get the addon name and version from the zip file

        # in a thread: listing a compressed tar reads the whole archive
        zip_info = await asyncio.to_thread(get_addon_zip_info, zip_path)
        zip_info.url = url
        await EventStream.update(
            event_id,
            description=f"Installing addon {zip_info.name} {zip_info.version}",
            status="in_progress",
            summary=zip_info.model_dump(exclude_none=True),
            progress=50,
            sender="background-installer",
            sender_type="system",
        )

        # Unpack the addon

        loop = asyncio.get_event_loop()

        with ThreadPoolExecutor() as executor:
            task = loop.run_in_executor(
                executor,
                unpack_addon_sync,
                zip_info,
            )
            (replaced,) = await asyncio.gather(task)

    await EventStream.update(
        event_id,
        description=f"Addon {zip_info.name} {zip_info.version} installed",
        status="finished",
        sender="background-installer",
        sender_type="system",
    )

    return zip_info, replaced

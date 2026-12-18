import hashlib
import os
from typing import Literal

import aiofiles
from fastapi import BackgroundTasks, Query, Request

from ayon_server.api.dependencies import CurrentUser, NoDelegatedAccess
from ayon_server.api.files import handle_download, handle_upload
from ayon_server.api.responses import EmptyResponse
from ayon_server.events import EventStream
from ayon_server.exceptions import (
    AyonException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from ayon_server.helpers.cloud import CloudUtils
from ayon_server.helpers.platform_tags import normalize_distro
from ayon_server.installer import background_installer
from ayon_server.installer.models import (
    InstallerManifest,
    SourceModel,
    SourcesPatchModel,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from ayon_server.types import Arch, Field, OPModel, Platform

from .common import (
    InstallResponseModel,
    get_desktop_dir,
    get_desktop_file_path,
    iter_names,
    load_json_file,
)
from .router import router

#
# Models
#


class Installer(InstallerManifest):
    @property
    def local_file_path(self) -> str:
        return get_desktop_file_path("installers", self.filename)

    @property
    def has_local_file(self) -> bool:
        return os.path.isfile(self.local_file_path)

    @property
    def path(self) -> str:
        return get_desktop_file_path("installers", f"{self.filename}.json")


class InstallerListModel(OPModel):
    installers: list[Installer] = Field(default_factory=list)


#
# Helpers
#


def get_manifest(filename: str) -> Installer:
    try:
        manifest_data = load_json_file("installers", f"{filename}.json")
        manifest = Installer(**manifest_data)
    except FileNotFoundError:
        raise NotFoundException(f"Installer manifest {filename} not found")
    except ValueError:
        raise AyonException(f"Failed to load installer manifest {filename}")
    if manifest.has_local_file:
        if "server" not in [s.type for s in manifest.sources]:
            manifest.sources.insert(0, SourceModel(type="server"))

    manifest.sources = [
        m
        for m in manifest.sources
        if not (m.url and CloudUtils.is_official_download_link(m.url))
    ]

    return manifest


#
# API
#


@router.get("/installers", response_model_exclude_none=True)
async def list_installers(
    user: CurrentUser,
    version: str | None = Query(None, description="Version of the package"),
    platform: Platform | None = Query(None, description="Platform of the package"),
    variant: Literal["production", "staging"] | None = Query(None),
    arch: Arch | None = Query(
        None,
        description=(
            "CPU architecture of the client. "
            "Returns installers built for it and generic ones (without arch)"
        ),
    ),
    distro_short: str | None = Query(
        None,
        alias="distroShort",
        description=(
            "Linux distribution of the client (e.g. rocky9). "
            "Returns installers built for it and generic ones (without distro)"
        ),
    ),
) -> InstallerListModel:
    return await get_installers(
        version=version,
        platform=platform,
        variant=variant,
        arch=arch,
        distro_short=distro_short,
    )


@router.post("/installers", status_code=201, dependencies=[NoDelegatedAccess])
async def create_installer(
    background_tasks: BackgroundTasks,
    user: CurrentUser,
    payload: Installer,
    url: str | None = Query(None, description="URL to the addon zip file"),
    overwrite: bool = Query(
        False, description="Deprecated. Use the force", deprecated=True
    ),
    force: bool = Query(False, description="Overwrite existing installer"),
) -> InstallResponseModel:
    event_id: str | None = None

    if not user.is_admin:
        raise ForbiddenException("Only admins can create installers")

    force = force or overwrite

    try:
        _ = get_manifest(payload.filename)
    except Exception:
        pass
    else:
        if not force:
            raise ConflictException("Installer already exists")

    _ = get_desktop_dir("installers", for_writing=True)

    if not force:
        # double-check - filename check might not be enough,
        # we must check whether there is a manifest with the same version
        # and platform variant (platform, distro, arch)
        existing_installers = await get_installers(
            version=payload.version,
            platform=payload.platform,
        )
        for existing in existing_installers.installers:
            if (
                existing.distro_short == payload.distro_short
                and existing.arch == payload.arch
            ):
                raise AyonException(
                    "Installer with the same version and platform "
                    f"({payload.platform_tag}) already exists"
                )

    if url:
        hash = hashlib.sha256(f"installer_install_{url}".encode()).hexdigest()

        query = """
            SELECT id FROM events
            WHERE topic = 'installer.install_from_url'
            AND hash = $1
        """

        res = await Postgres.fetch(query, hash)
        if res:
            event_id = res[0]["id"]

            assert event_id

            await EventStream.update(
                event_id,
                description="Reinstalling installer from URL",
                summary={"url": url},
                status="pending",
                retries=0,
            )
        else:
            event_id = await EventStream.dispatch(
                "installer.install_from_url",
                hash=hash,
                description="Installing installer from URL",
                summary={"url": url},
                user=user.name,
                finished=False,
            )

        assert event_id
        background_tasks.add_task(background_installer.enqueue, event_id)

    async with aiofiles.open(payload.path, "w") as f:
        await f.write(payload.manifest_json())

    return InstallResponseModel(event_id=event_id)


@router.get("/installers/{filename}")
async def download_installer_file(user: CurrentUser, filename: str):
    installers_dir = get_desktop_dir("installers", for_writing=False)
    return await handle_download(filename, root_dir=installers_dir)


@router.put("/installers/{filename}", status_code=204, dependencies=[NoDelegatedAccess])
async def upload_installer_file(user: CurrentUser, request: Request, filename: str):
    if not user.is_admin:
        raise ForbiddenException("Only admins can upload installers")

    manifest = get_manifest(filename)

    if manifest.filename != filename:
        raise AyonException("Filename in manifest does not match")

    response = await handle_upload(request, manifest.local_file_path)

    await EventStream.dispatch(
        "installer.install",
        description=f"Installed installer: {filename}",
        summary={"filename": filename},
        user=user.name,
        finished=True,
    )
    return response


@router.delete("/installers/{filename}", status_code=204)
async def delete_installer_file(user: CurrentUser, filename: str):
    if not user.is_admin:
        raise ForbiddenException("Only admins can delete installers")
    manifest = get_manifest(filename)
    if manifest.has_local_file:
        os.remove(manifest.local_file_path)
    os.remove(manifest.path)
    return EmptyResponse(status_code=204)


@router.patch(
    "/installers/{filename}", status_code=204, dependencies=[NoDelegatedAccess]
)
async def patch_installer(user: CurrentUser, filename: str, payload: SourcesPatchModel):
    """Update sources for an installer"""
    if not user.is_admin:
        raise ForbiddenException("Only admins can patch installers")

    manifest = get_manifest(filename)

    if manifest.filename != filename:
        raise AyonException("Filename in manifest does not match")

    manifest.sources = payload.sources

    async with aiofiles.open(manifest.path, "w") as f:
        await f.write(manifest.manifest_json())
    return EmptyResponse(status_code=204)


def _installer_sort_key(installer: Installer) -> tuple[bool, bool, bool]:
    # Older launchers use the first installer matching version and platform,
    # so the most compatible variant of each platform must be listed first:
    # x86_64 (or unspecified) arch (x86_64 macOS build runs on arm too),
    # then generic (no distro) builds
    return (
        installer.arch not in (None, "x86_64"),
        installer.distro_short is not None,
        installer.arch is not None,
    )


async def get_installers(
    version: str | None = None,
    platform: Platform | None = None,
    variant: Literal["production", "staging"] | None = None,
    *,
    arch: Arch | None = None,
    distro_short: str | None = None,
) -> InstallerListModel:
    """List installers.

    `arch` and `distro_short` filters match installers built for the given
    arch / distribution and generic installers (without arch / distribution).
    """
    result: list[Installer] = []
    distro_short = normalize_distro(distro_short)

    if variant in ["production", "staging"]:
        r = await Postgres.fetch(
            f"""
            SELECT data->>'installer_version' as v
            FROM bundles WHERE is_{variant} IS TRUE
            """
        )
        if r:
            version = r[0]["v"]
        else:
            raise NotFoundException(f"No {variant} bundle found")

    for filename in iter_names("installers"):
        try:
            manifest = get_manifest(filename)
        except Exception as e:
            logger.warning(f"Failed to load manifest file {filename}: {e}")
            continue

        if filename != manifest.filename:
            logger.warning(
                f"Filenames in manifest don't match: {filename} != {manifest.filename}"
            )
            continue

        # Filtering

        if platform is not None and platform != manifest.platform:
            continue

        if version is not None and version != manifest.version:
            continue

        if arch is not None and manifest.arch not in (None, arch):
            continue

        if distro_short is not None and manifest.distro_short not in (
            None,
            distro_short,
        ):
            continue

        result.append(manifest)

    result.sort(key=_installer_sort_key)
    return InstallerListModel(installers=result)

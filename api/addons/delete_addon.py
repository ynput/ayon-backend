import os
from typing import Annotated

import aioshutil
from fastapi import Query, Request

from ayon_server.addons import AddonLibrary
from ayon_server.api.dependencies import CurrentUser
from ayon_server.api.lifespan import unload_removed_addon_versions
from ayon_server.api.responses import EmptyResponse
from ayon_server.events import EventStream
from ayon_server.exceptions import AyonException, ForbiddenException, NotFoundException

# from ayon_server.lib.postgres import Postgres
from .router import router


async def delete_addon_directory(addon_name: str, addon_version: str | None = None):
    """Delete an addon or addon version from the disk"""
    library = AddonLibrary.getinstance()
    addon_definition = library.get(addon_name)
    if addon_definition is None:
        raise NotFoundException("Addon not found")

    addon_dir = addon_definition.addon_dir
    is_empty = not os.listdir(addon_dir)

    if not is_empty and addon_version is not None:
        addon = addon_definition.versions.get(addon_version)
        if addon is None:
            raise NotFoundException("Addon version not found")

        version_dir = addon.addon_dir
        try:
            await aioshutil.rmtree(version_dir)  # type: ignore[call-arg]
        except Exception as e:
            raise AyonException(
                f"Failed to delete {addon_name} {addon_version} directory: {e}"
            )

    is_empty = not os.listdir(addon_dir)

    if (addon_version is None) or is_empty:
        try:
            await aioshutil.rmtree(addon_dir)  # type: ignore[call-arg]
        except Exception as e:
            raise AyonException(f"Failed to delete {addon_name} directory: {e}")


async def unload_deleted_addon(
    request: Request, addon_name: str, addon_version: str | None = None
) -> None:
    """Unload the deleted addon here at once, and on every replica by an event.

    Versions that implement teardown need no restart, the others ask for one:
    see lifespan.unload_removed_addon_versions. The event goes out even when
    nothing was loaded here (e.g. a version broken on this replica only): every
    replica checks the disk for itself.
    """
    await unload_removed_addon_versions(request.app)
    what = f"{addon_name} {addon_version}" if addon_version else addon_name
    await EventStream.dispatch(
        "addon.hot_unload",
        description=f"Unloading addon {what}",
        summary={"name": addon_name, "version": addon_version},
        finished=False,  # replicas finish it (lifespan.confirm_hot_unload)
    )


async def delete_and_unload(
    request: Request, addon_name: str, addon_version: str | None = None
) -> None:
    try:
        await delete_addon_directory(addon_name, addon_version)
    except NotFoundException:
        raise  # nothing was deleted
    except Exception:
        # unload what was deleted before the failure
        await unload_deleted_addon(request, addon_name, addon_version)
        raise
    await unload_deleted_addon(request, addon_name, addon_version)


@router.delete("/{addon_name}")
async def delete_addon(
    user: CurrentUser,
    request: Request,
    addon_name: str,
    purge: Annotated[bool, Query(title="Purge all data related to the addon")] = False,
) -> EmptyResponse:
    """Delete an addon"""

    if not user.is_admin:
        raise ForbiddenException("Only admins can delete addons")

    await delete_and_unload(request, addon_name)

    if purge:
        # TODO: implement purge
        pass

    return EmptyResponse()


@router.delete("/{addon_name}/{addon_version}")
async def delete_addon_version(
    user: CurrentUser,
    request: Request,
    addon_name: str,
    addon_version: str,
    purge: Annotated[bool, Query(title="Purge all data related to the addon")] = False,
) -> EmptyResponse:
    """Delete an addon version"""

    if not user.is_admin:
        raise ForbiddenException("Only admins can delete addons")

    await delete_and_unload(request, addon_name, addon_version)

    if purge:
        pass
        # TODO: implement purge

    return EmptyResponse()

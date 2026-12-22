import os
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import Query

from ayon_server.addons import AddonLibrary
from ayon_server.api.dependencies import AllowGuests, CurrentUser
from ayon_server.api.responses import EmptyResponse
from ayon_server.config import get_addons_dir
from ayon_server.entities import UserEntity
from ayon_server.events import EventStream
from ayon_server.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from ayon_server.helpers.migrate_addon_settings import dispatch_settings_events
from ayon_server.installer.common import (
    list_dependency_packages,
    list_installer_versions,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_traceback, logger
from ayon_server.types import Field, OPModel, Platform
from ayon_server.utils import RequestCoalescer

from .actions import copy_staging_settings
from .check_bundle import CheckBundleResponseModel, check_bundle
from .migration import migrate_server_addon_settings, migrate_settings
from .models import BundleDataModel, BundleModel, BundlePatchModel, ListBundleModel
from .router import router

#
# List all bundles
#


async def _list_bundles(archived: bool = False):
    result: list[BundleModel] = []
    production_bundle: str | None = None
    staging_bundle: str | None = None
    dev_bundles: list[str] = []

    cond = ""
    if not archived:
        cond = "WHERE is_archived IS FALSE"

    query = f"""
        SELECT
            name, is_production, is_staging, is_dev,
            is_archived, active_user, created_at, updated_at, data
        FROM bundles
        {cond}
        ORDER BY created_at DESC
    """

    async for row in Postgres.iterate(query):
        data = BundleDataModel.model_validate(row["data"])
        bundle = BundleModel(
            name=row["name"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            addons=data.addons,
            installer_version=data.installer_version,
            dependency_packages=data.dependency_packages,
            description=data.description,
            is_production=row["is_production"],
            is_staging=row["is_staging"],
            is_archived=row["is_archived"],
            is_dev=row["is_dev"],
            is_project=data.is_project,
            active_user=row["active_user"],
            addon_development=data.addon_development,
        )

        # helper top-level attributes (for convenience not crawling the list)
        if row["is_production"]:
            production_bundle = row["name"]
        if row["is_staging"]:
            staging_bundle = row["name"]
        if row["is_dev"]:
            dev_bundles.append(row["name"])

        result.append(bundle)

    return ListBundleModel(
        bundles=result,
        production_bundle=production_bundle,
        staging_bundle=staging_bundle,
        dev_bundles=dev_bundles,
    )


@router.get("/bundles", dependencies=[AllowGuests])
async def list_bundles(
    user: CurrentUser,
    archived: bool = Query(False, description="Include archived bundles"),
) -> ListBundleModel:
    coalesce = RequestCoalescer()
    return await coalesce(_list_bundles, archived)


async def _post_commit(message: str, coro: Awaitable[Any]) -> None:
    """Await a post-commit step, logging its failure instead of raising.

    The change is already committed at this point, so failing the request
    (or skipping the remaining steps) would only hide it from other replicas.
    """
    try:
        await coro
    except Exception:
        log_traceback(message)


#
# Create a new bundle
#


async def _create_new_bundle(
    bundle: BundleModel,
    *,
    user: UserEntity | None = None,
) -> Callable[[], Awaitable[None]]:
    """Create a new bundle.

    Returns a coroutine function, which must be awaited after the commit.
    """

    assert await Postgres.is_in_transaction(), (
        "_create_new_bundle must be called in a transaction"
    )

    # Clear constrained values if they are being updated
    if bundle.is_production:
        await Postgres.execute(
            "UPDATE bundles SET is_production = FALSE, updated_at = NOW()"
            " WHERE is_production = TRUE"
        )
    if bundle.is_staging:
        await Postgres.execute(
            "UPDATE bundles SET is_staging = FALSE, updated_at = NOW()"
            " WHERE is_staging = TRUE"
        )
    if bundle.active_user:
        await Postgres.execute(
            "UPDATE bundles SET active_user = NULL, updated_at = NOW()"
            " WHERE active_user = $1",
            bundle.active_user,
        )

    data = bundle.to_data().model_dump(by_alias=False)
    if data["description"] is None:
        data.pop("description")

    query = """
        INSERT INTO bundles
        (name, data, is_production, is_staging, is_dev, active_user,
         created_at, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
    """

    # we ignore is_archived. it does not make sense to create
    # an archived bundle

    await Postgres.execute(
        query,
        bundle.name,
        data,
        bundle.is_production,
        bundle.is_staging,
        bundle.is_dev,
        bundle.active_user,
        bundle.created_at,
        bundle.updated_at,
    )

    stat = ""
    if bundle.is_production:
        stat = " production"
    elif bundle.is_staging:
        stat = " staging"
    elif bundle.is_dev:
        stat = " development"

    async def finalize() -> None:
        if bundle.is_production or bundle.is_staging:
            await _post_commit(
                "Unable to clear addon list cache",
                AddonLibrary.clear_addon_list_cache(),
            )

        await _post_commit(
            "Unable to dispatch bundle.created event",
            EventStream.dispatch(
                "bundle.created",
                user=user.name if user else None,
                description=f"New{stat} bundle '{bundle.name}' created",
                summary={
                    "name": bundle.name,
                    "isProduction": bundle.is_production,
                    "isStaging": bundle.is_staging,
                    "isDev": bundle.is_dev,
                },
                payload=data,
            ),
        )

    return finalize


@router.post("/bundles/check")
async def check_bundle_compatibility(
    user: CurrentUser,
    bundle: BundleModel,
) -> CheckBundleResponseModel:
    return await check_bundle(bundle)


@router.post("/bundles", status_code=201)
async def create_new_bundle(
    bundle: BundleModel,
    user: CurrentUser,
    force: bool = Query(False, description="Force creation of bundle"),
) -> EmptyResponse:
    if not user.is_admin:
        raise ForbiddenException("Only admins can create bundles")

    if not force:
        res = await check_bundle(bundle)
        if not res.success:
            raise BadRequestException(res.message())

    for system_addon_name, addon_definition in AddonLibrary.items():
        if addon_definition.is_system:
            if system_addon_name not in bundle.addons:
                logger.debug(
                    f"Adding system addon {system_addon_name} to bundle {bundle.name}"
                )
                if addon_definition.latest:
                    bundle.addons[system_addon_name] = addon_definition.latest.version

    if bundle.is_project:
        if bundle.is_production or bundle.is_staging:
            raise BadRequestException(
                "Project bundles cannot be set as production or staging"
            )

        if bundle.is_dev:
            raise BadRequestException("Project bundles cannot be set as development")

        for addon_name in list(bundle.addons.keys()):
            adef = AddonLibrary.get(addon_name)
            if adef is None:
                raise BadRequestException(f"Addon {addon_name} does not exist")
            if not adef.project_can_override_addon_version:
                bundle.addons.pop(addon_name)

    async with Postgres.transaction():
        finalize = await _create_new_bundle(bundle, user=user)
    await finalize()

    return EmptyResponse(status_code=201)


#
# Update a bundle
#


async def _update_bundle(
    bundle_name: str,
    patch: BundlePatchModel,
    user: UserEntity,
    *,
    force: bool = False,
) -> Callable[[], Awaitable[None]]:
    """Update the bundle.

    Returns a coroutine function, which must be awaited after the commit
    (of the outer transaction if there is one), so other replicas see
    the committed state when handling bundle.updated event.
    """

    addon_library = AddonLibrary.getinstance()

    async with Postgres.transaction():
        res = await Postgres.fetch(
            "SELECT * FROM bundles WHERE name = $1 FOR UPDATE", bundle_name
        )
        if not res:
            raise NotFoundException("Bundle not found")

        row = res[0]
        stored_data = BundleDataModel.model_validate(row["data"])
        addons = dict(stored_data.addons)
        original_addons = dict(addons)

        # Only clean up non-existent addons when the addon list is being
        # patched. Otherwise e.g. promoting a bundle to production would
        # silently drop addons that are just temporarily unavailable.
        if patch.addons is not None:
            for addon_name, addon_version in list(addons.items()):
                # Project bundle placeholders (and disabled addons) are not
                # real versions. Only validate addon existence in that case.
                if addon_version in (None, "__inherit__", "__disable__"):
                    if AddonLibrary.get(addon_name) is None:
                        logger.warning(
                            f"Addon {addon_name} does not exist, "
                            f"removing from bundle {bundle_name}"
                        )
                        addons.pop(addon_name, None)
                    continue

                # Broken addons are unloaded from the library, but they are
                # still installed. Keep them in the bundle.
                if AddonLibrary.is_broken(addon_name, addon_version):
                    continue

                try:
                    AddonLibrary.addon(addon_name, addon_version)
                except NotFoundException:
                    # Installed, but this server has not loaded it yet
                    if (d := get_addons_dir()) and os.path.isdir(
                        os.path.join(d, addon_name, addon_version)
                    ):
                        continue
                    logger.warning(
                        f"Addon {addon_name} version {addon_version} does not exist, "
                        f"removing from bundle {bundle_name}"
                    )
                    addons.pop(addon_name, None)

        installer_version = stored_data.installer_version
        if installer_version is not None:
            existing_installer_versions = await list_installer_versions()
            if installer_version not in existing_installer_versions:
                logger.warning(
                    f"Installer version {installer_version} does not exist, "
                    f"removing from bundle {bundle_name}"
                )
                installer_version = None

        dependency_packages = dict(stored_data.dependency_packages.root)
        if dependency_packages:
            existing_dependency_packages = await list_dependency_packages()
            for platform, filename in list(dependency_packages.items()):
                if filename is None:
                    continue
                if filename not in existing_dependency_packages.get(platform, []):
                    logger.warning(
                        f"Dependency package {filename} does not exist, "
                        f"removing from bundle {bundle_name}"
                    )
                    dependency_packages.pop(platform)

        bundle = BundleModel(
            name=row["name"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            addons=addons,
            installer_version=installer_version,
            dependency_packages=dependency_packages,
            addon_development=stored_data.addon_development,
            description=stored_data.description,
            is_production=row["is_production"],
            is_staging=row["is_staging"],
            is_dev=row["is_dev"],
            is_project=stored_data.is_project,
            active_user=row["active_user"],
            is_archived=row["is_archived"],
        )

        if patch.is_archived and (bundle.is_production or bundle.is_staging):
            raise BadRequestException(
                "Cannot archive bundle that is production or staging"
            )

        # Sanity checks

        if bundle.is_project:
            if patch.is_production or patch.is_staging:
                raise BadRequestException("Cannot update production or staging bundle")
            if patch.is_dev:
                raise BadRequestException("Cannot update dev bundle")

        #
        # Dev specific fields
        #

        if bundle.is_dev:
            logger.debug(f"Updating dev bundle {bundle.name}")
            if "active_user" in patch.model_dump(exclude_unset=True, by_alias=False):
                await Postgres.execute(
                    "UPDATE bundles SET active_user = NULL, updated_at = NOW()"
                    " WHERE active_user = $1",
                    patch.active_user,
                )
                bundle.active_user = patch.active_user

            if patch.addon_development is not None:
                bundle.addon_development = patch.addon_development

            if patch.installer_version is not None:
                bundle.installer_version = patch.installer_version
        else:
            logger.debug(f"Updating bundle {bundle.name}")
            bundle.active_user = None

        # Dependency packages
        # Can be patched for both dev and non-dev bundles

        if patch.dependency_packages is not None:
            bundle.dependency_packages = patch.dependency_packages

        # Addons
        # Can be patched for both dev and non-dev bundles
        # But when patching a non-dev bundle, only server addons can be patched

        # Tuple of addon_name, previous_version, new_version
        server_bundle_migrations = []

        if patch.addons is not None:
            addons = {**bundle.addons}
            for addon_name, addon_version in patch.addons.items():
                addon_definition = addon_library.get(addon_name)
                if addon_definition is None:
                    logger.warning(f"Addon {addon_name} does not exist, ignoring")
                    continue
                is_server = addon_definition.addon_type == "server"

                # Automatically migrate server addon settings
                if is_server and addon_name in addons:
                    original_version = addons[addon_name]
                    new_version = addon_version
                    if (
                        original_version
                        and new_version
                        and original_version != new_version
                    ):
                        server_bundle_migrations.append(
                            (addon_name, addons[addon_name], addon_version)
                        )

                # Clients (the web UI) may send the complete addon list back,
                # so only reject actual version changes of non-server addons.
                if (
                    not bundle.is_dev
                    and not force
                    and not is_server
                    and addons.get(addon_name) != addon_version
                ):
                    raise BadRequestException(
                        f"Addon {addon_name} is not a server addon and cannot be "
                        "patched on a non-dev bundle"
                    )

                if addon_version is None:
                    addons.pop(addon_name, None)
                    continue

                # TODO: check if addon version exists
                addons[addon_name] = addon_version
            bundle.addons = addons

        # Validate the bundle
        # Only when its addons change or it is being promoted to production
        # or staging, so that an already broken bundle (e.g. with an addon
        # that has been removed from the server) can still be archived
        # or have its dependency packages changed.

        needs_validation = (
            bundle.addons != original_addons
            or (patch.is_production and not bundle.is_production)
            or (patch.is_staging and not bundle.is_staging)
        )

        if needs_validation and not force:
            bstat = await check_bundle(bundle)
            if not bstat.success:
                raise BadRequestException(bstat.message())

        if "description" in patch.model_fields_set:
            bundle.description = patch.description

        data = bundle.to_data(stored_data).model_dump(by_alias=False)
        if data["description"] is None:
            data.pop("description")

        if patch.is_archived is not None:
            bundle.is_archived = patch.is_archived

        if patch.is_dev is not None:
            bundle.is_dev = patch.is_dev

        if patch.is_production is not None:
            if patch.is_production:
                await Postgres.execute(
                    "UPDATE bundles SET is_production = FALSE, updated_at = NOW()"
                    " WHERE is_production = TRUE"
                )
            bundle.is_production = patch.is_production

        if patch.is_staging is not None:
            if patch.is_staging:
                await Postgres.execute(
                    "UPDATE bundles SET is_staging = FALSE, updated_at = NOW()"
                    " WHERE is_staging = TRUE"
                )
            bundle.is_staging = patch.is_staging

        # Update the bundle

        await Postgres.execute(
            """
            UPDATE bundles
            SET
                data = $1,
                is_production = $2,
                is_staging = $3,
                is_dev = $4,
                active_user = $5,
                is_archived = $6,
                updated_at = NOW()
            WHERE name = $7
            """,
            data,
            bundle.is_production,
            bundle.is_staging,
            bundle.is_dev,
            bundle.active_user,
            bundle.is_archived,
            bundle_name,
        )

    async def finalize() -> None:
        # Server addon settings migration walks all project schemas,
        # so it runs after the commit to avoid holding the bundle locks.
        settings_events: list[dict[str, Any]] = []
        variants = []
        if bundle.is_production:
            variants.append("production")
        if bundle.is_staging:
            variants.append("staging")

        for addon_name, previous_version, new_version in server_bundle_migrations:
            if not (previous_version and new_version):
                continue
            for variant in variants:
                try:
                    settings_events += await migrate_server_addon_settings(
                        addon_name,
                        previous_version,
                        new_version,
                        source_variant=variant,
                        target_variant=variant,
                    )
                except Exception:
                    log_traceback(
                        f"Unable to migrate {addon_name} {variant} settings "
                        f"from {previous_version} to {new_version}"
                    )

        if (
            patch.is_production is not None
            or patch.is_staging is not None
            or bundle.addons != original_addons
        ):
            await _post_commit(
                "Unable to clear addon list cache",
                addon_library.clear_addon_list_cache(),
            )

        await _post_commit(
            "Unable to dispatch bundle.updated event",
            EventStream.dispatch(
                "bundle.updated",
                description=patch.get_changes_description(bundle_name),
                summary={
                    "name": bundle_name,
                    "changedFields": patch.get_changed_fields(),
                    "isProduction": bundle.is_production,
                    "isStaging": bundle.is_staging,
                    "isArchived": bundle.is_archived,
                    "isDev": bundle.is_dev,
                    "isProject": bundle.is_project,
                },
                payload=data,
            ),
        )
        await _post_commit(
            "Unable to dispatch settings.changed events",
            dispatch_settings_events(settings_events, user.name),
        )

    return finalize


@router.patch("/bundles/{bundle_name}", status_code=204)
async def update_bundle(
    bundle_name: str,
    patch: BundlePatchModel,
    user: CurrentUser,
    build: list[Platform] | None = Query(
        None,
        title="Request build",
        description="Build dependency packages for selected platforms",
    ),
    force: bool = Query(
        False,
        description=(
            "Skip compatibility validation and allow client addon changes "
            "also on non-development bundles"
        ),
    ),
) -> EmptyResponse:
    if not user.is_admin:
        raise ForbiddenException("Only admins can patch bundles")

    finalize = await _update_bundle(bundle_name, patch, user, force=force)
    await finalize()

    if build:
        # TODO
        pass

    return EmptyResponse(status_code=204)


#
# Delete bundle
#


async def delete_bundle(bundle_name: str):
    row = await Postgres.fetchrow(
        """
        DELETE FROM bundles WHERE name = $1
        RETURNING is_production, is_staging, is_dev
        """,
        bundle_name,
    )
    if row is None:
        return

    if row["is_production"] or row["is_staging"] or row["is_dev"]:
        await AddonLibrary.clear_addon_list_cache()

    await EventStream.dispatch(
        "bundle.deleted",
        description=f"Bundle '{bundle_name}' deleted",
        summary={
            "name": bundle_name,
            "isProduction": row["is_production"],
            "isStaging": row["is_staging"],
            "isDev": row["is_dev"],
        },
    )


@router.delete("/bundles/{bundle_name}", status_code=204)
async def delete_existing_bundle(
    bundle_name: str,
    user: CurrentUser,
) -> EmptyResponse:
    if not user.is_admin:
        raise ForbiddenException("Only admins can delete bundles")
    await delete_bundle(bundle_name)
    return EmptyResponse(status_code=204)


#
# Bundle actions
#


class BundleActionModel(OPModel):
    action: Literal["promote"] = Field(..., example="promote")


@router.post("/bundles/{bundle_name}", status_code=201)
async def bundle_actions(
    bundle_name: str,
    action: BundleActionModel,
    user: CurrentUser,
) -> EmptyResponse:
    """Perform actions on bundles."""

    async with Postgres.transaction():
        res = await Postgres.fetch(
            "SELECT * FROM bundles WHERE name = $1 FOR UPDATE", bundle_name
        )
        if not res:
            raise NotFoundException("Bundle not found")
        row = res[0]
        bundle = BundleModel(
            **BundleDataModel.model_validate(row["data"]).model_dump(
                include=set(BundleDataModel.model_fields), by_alias=False
            ),
            name=row["name"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            is_production=row["is_production"],
            is_staging=row["is_staging"],
            is_archived=row["is_archived"],
            is_dev=row["is_dev"],
        )

        if bundle.is_archived:
            raise BadRequestException("Archived bundles cannot be modified")

        if action.action == "promote":
            if not user.is_admin:
                raise ForbiddenException("Only admins can promote bundles")
            bstat = await check_bundle(bundle)
            if not bstat.success:
                raise BadRequestException(bstat.message())
            await copy_staging_settings(bundle, user)
            finalize = await _update_bundle(
                bundle_name,
                BundlePatchModel(is_production=True),
                user,
                force=True,  # Already validated above
            )
        else:
            raise BadRequestException(f"Unknown action: {action.action}")
    await finalize()

    return EmptyResponse(status_code=204)


class MigrateBundleSettingsRequest(OPModel):
    source_bundle: str = Field(..., example="old-bundle", description="Source bundle")
    target_bundle: str = Field(..., example="new-bundle", description="Target bundle")
    source_variant: str = Field(..., example="production", description="Source variant")
    target_variant: str = Field(..., example="staging", description="Target variant")
    with_projects: bool = Field(
        True,
        example=True,
        description="Migrate project settings",
    )


@router.post("/migrateSettingsByBundle")
async def migrate_settings_by_bundle(
    user: CurrentUser,
    request: MigrateBundleSettingsRequest,
) -> None:
    """Migrate settings of the addons based on the bundles.

    When called, it collects a list of addons that are present in
    both source and target bundles and migrates the settings of the
    addons from the source to the target bundle.

    Target bundle should be a production or staging bundle (or a dev bundle),
    but source bundle can be any bundle.
    """
    if not user.is_admin:
        raise ForbiddenException("Only admins can migrate bundle settings")

    await migrate_settings(
        request.source_bundle,
        request.target_bundle,
        request.source_variant,
        request.target_variant,
        request.with_projects,
        user_name=user.name,
    )

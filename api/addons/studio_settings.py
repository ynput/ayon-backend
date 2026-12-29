from typing import Any

from fastapi import Query
from pydantic import ValidationError

from ayon_server.addons import AddonLibrary
from ayon_server.api.dependencies import CurrentUser
from ayon_server.api.responses import EmptyResponse
from ayon_server.events import EventStream
from ayon_server.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.models.field_info import format_validation_errors
from ayon_server.settings.overrides import extract_overrides, list_overrides
from ayon_server.settings.postprocess import postprocess_settings_schema
from ayon_server.settings.set_addon_settings import set_addon_settings
from ayon_server.types import PROJECT_NAME_REGEX, Field, OPModel

from .common import (
    ModifyOverridesRequestModel,
    get_settings_source_addon,
    pin_override,
    remove_override,
)
from .router import router


class SettingsVersionsResponseModel(OPModel):
    versions: list[str] = Field(
        default_factory=list,
        title="Versions",
        description="Addon versions with stored settings, installed or not",
    )


@router.get("/{addon_name}/settingsVersions")
async def get_addon_settings_versions(
    addon_name: str,
    user: CurrentUser,
    project_name: str | None = Query(None, pattern=PROJECT_NAME_REGEX),
    variant: str | None = Query(None),
) -> SettingsVersionsResponseModel:
    """Return the versions of the addon that have stored overrides.

    This includes versions whose package is no longer installed,
    so their settings can still be copied to an installed version.
    With `variant`, only overrides stored for that variant are considered.
    """

    if not user.is_manager:
        raise ForbiddenException

    conds = "WHERE addon_name = $1"
    args = [addon_name]
    if variant:
        conds += " AND variant = $2"
        args.append(variant)

    query = f"SELECT DISTINCT addon_version FROM public.settings {conds}"
    if project_name:
        query += f"""
            UNION
            SELECT DISTINCT addon_version FROM project_{project_name}.settings
            {conds}
        """
    try:
        rows = await Postgres.fetch(query, *args)
    except Postgres.UndefinedTableError:
        raise NotFoundException(f"Project {project_name} does not exist") from None

    versions = [row["addon_version"] for row in rows]
    return SettingsVersionsResponseModel(versions=versions)


@router.get("/{addon_name}/{addon_version}/schema")
async def get_addon_settings_schema(
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
) -> dict[str, Any]:
    """Return the JSON schema of the addon settings."""

    if (addon := AddonLibrary.addon(addon_name, addon_version)) is None:
        raise NotFoundException(f"Addon {addon_name} {addon_version} not found")

    model = addon.get_settings_model()

    if model is None:
        return {}

    context = {
        "addon": addon,
        "settings_variant": variant,
        "user_name": user.name,
    }

    schema = model.model_json_schema()
    await postprocess_settings_schema(schema, model, context=context)
    schema["title"] = addon.friendly_name
    return schema


@router.get("/{addon_name}/{addon_version}/settings", response_model=dict[str, Any])
async def get_addon_studio_settings(
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
    as_version: str | None = Query(None, alias="as"),
) -> dict[str, Any]:
    """Return the settings (including studio overrides) of the given addon.

    With `as`, stored settings of a version that is no longer installed
    can be read too, converted to the installed `as` version.
    """

    # Copying project settings also reads the studio settings of the source
    # version, which may have overrides stored only in the project.
    addon = await get_settings_source_addon(
        addon_name, addon_version, as_version, require_stored=False
    )

    settings = await addon.get_studio_settings(variant=variant, as_version=as_version)
    if not settings:
        return {}
    return settings.model_dump(by_alias=True)


@router.post("/{addon_name}/{addon_version}/settings", status_code=204)
async def set_addon_studio_settings(
    payload: dict[str, Any],
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
) -> EmptyResponse:
    """Set the studio overrides for the given addon."""

    if not user.is_manager:
        raise ForbiddenException

    explicit_pins = payload.pop("__pinned_fields__", None)
    explicit_unpins = payload.pop("__unpinned_fields__", None)

    addon = AddonLibrary.addon(addon_name, addon_version)
    original = await addon.get_studio_settings(variant=variant)
    existing = await addon.get_studio_overrides(variant=variant)
    model = addon.get_settings_model()
    if (original is None) or (model is None):
        raise BadRequestException("This addon does not have settings")
    try:
        data = extract_overrides(
            original,
            model(**payload),
            existing=existing,
            explicit_pins=explicit_pins,
            explicit_unpins=explicit_unpins,
        )
    except ValidationError as e:
        raise BadRequestException(
            "Invalid settings", errors=format_validation_errors(e.errors())
        ) from e

    await set_addon_settings(
        addon_name,
        addon_version,
        data,
        variant=variant,
        user_name=user.name,
    )

    return EmptyResponse()


@router.get("/{addon_name}/{addon_version}/overrides")
async def get_addon_studio_overrides(
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
    as_version: str | None = Query(None, alias="as"),
):
    if not user.is_manager:
        raise ForbiddenException

    addon = await get_settings_source_addon(addon_name, addon_version, as_version)
    settings = await addon.get_studio_settings(variant=variant, as_version=as_version)
    if settings is None:
        return {}
    overrides = await addon.get_studio_overrides(variant=variant, as_version=as_version)
    return list_overrides(settings, overrides)


@router.delete("/{addon_name}/{addon_version}/overrides", status_code=204)
async def delete_addon_studio_overrides(
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
) -> EmptyResponse:
    if not user.is_manager:
        raise ForbiddenException

    await set_addon_settings(
        addon_name,
        addon_version,
        None,
        variant=variant,
        user_name=user.name,
    )
    return EmptyResponse()


@router.post("/{addon_name}/{addon_version}/overrides", status_code=204)
async def modify_studio_overrides(
    payload: ModifyOverridesRequestModel,
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
) -> EmptyResponse:
    if not user.is_manager:
        raise ForbiddenException

    if payload.action == "delete":
        await remove_override(
            addon_name,
            addon_version,
            payload.path,
            variant=variant,
            user_name=user.name,
        )
    elif payload.action == "pin":
        await pin_override(
            addon_name,
            addon_version,
            payload.path,
            variant=variant,
            user_name=user.name,
        )

    return EmptyResponse()


#
# Raw overrides. No validation or processing is done on these.
#


@router.get("/{addon_name}/{addon_version}/rawOverrides")
async def get_raw_addon_studio_overrides(
    addon_name: str,
    addon_version: str,
    user: CurrentUser,
    variant: str = Query("production"),
) -> dict[str, Any]:
    if not user.is_admin:
        raise ForbiddenException("Only admins can access raw overrides")

    result = await Postgres.fetch(
        """
        SELECT data FROM settings
        WHERE addon_name = $1
        AND addon_version = $2
        AND variant = $3
        """,
        addon_name,
        addon_version,
        variant,
    )

    if not result:
        return {}

    return result[0]["data"]


@router.put("/{addon_name}/{addon_version}/rawOverrides", status_code=204)
async def set_raw_addon_studio_overrides(
    addon_name: str,
    addon_version: str,
    payload: dict[str, Any],
    user: CurrentUser,
    variant: str = Query("production"),
) -> EmptyResponse:
    """Set raw studio overrides for an addon.

    Warning: this endpoint is not intended for general use and should only be used by
    administrators. It bypasses the normal validation and processing that occurs when
    modifying studio overrides through the normal API.

    It won't trigger any events or validation checks, and may result in unexpected
    behaviour if used incorrectly.
    """
    if not user.is_admin:
        raise ForbiddenException("Only admins can access raw overrides")

    res = await Postgres.fetch(
        """
        WITH existing AS (
            SELECT data AS original_data
            FROM settings
            WHERE addon_name = $1 AND addon_version = $2 AND variant = $3
        )
        INSERT INTO settings
            (addon_name, addon_version, variant, data)
        VALUES
            ($1, $2, $3, $4)
        ON CONFLICT (addon_name, addon_version, variant)
            DO UPDATE SET data = $4
        RETURNING
            (SELECT original_data FROM existing) AS original_data,
            settings.data AS updated_data;
        """,
        addon_name,
        addon_version,
        variant,
        payload,
    )
    if not res:
        return EmptyResponse()
    original_data = res[0]["original_data"]
    updated_data = res[0]["updated_data"]
    payload = {
        "originalValue": original_data or {},
        "newValue": updated_data or {},
    }

    description = (
        f"{addon_name} {addon_version} {variant} overrides changed using low-level API"
    )
    await EventStream.dispatch(
        topic="settings.changed",
        description=description,
        summary={
            "addon_name": addon_name,
            "addon_version": addon_version,
            "variant": variant,
        },
        user=user.name,
        payload=payload,
    )
    return EmptyResponse()

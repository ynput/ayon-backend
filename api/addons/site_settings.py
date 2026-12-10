import copy
from typing import Any

from pydantic import ValidationError

from ayon_server.addons import AddonLibrary
from ayon_server.api.dependencies import CurrentUser, SiteID
from ayon_server.api.responses import EmptyResponse
from ayon_server.exceptions import BadRequestException, NotFoundException
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from ayon_server.models.field_info import format_validation_errors
from ayon_server.settings.postprocess import (
    populate_schema_defaults,
    postprocess_settings_schema,
)

from .router import router


@router.get("/{addon_name}/{version}/siteSettings/schema")
async def get_addon_site_settings_schema(
    addon_name: str,
    version: str,
    user: CurrentUser,
) -> dict[str, Any]:
    """Return the JSON schema of the addon site settings."""

    if (addon := AddonLibrary.addon(addon_name, version)) is None:
        raise NotFoundException(f"Addon {addon_name} {version} not found")

    model = addon.get_site_settings_model()

    if model is None:
        logger.error(f"No site settings schema for addon {addon_name}")
        return {}

    schema = copy.deepcopy(model.model_json_schema())
    populate_schema_defaults(schema, model)
    context = {
        "addon": addon,
        "user_name": user.name,
    }

    await postprocess_settings_schema(schema, model, context=context)
    schema["title"] = addon.friendly_name
    return schema


# TODO: consider adding an optional user_name query parameter to
# allow managers and admins to retrieve site_overrides of other users


@router.get("/{addon_name}/{version}/siteSettings")
async def get_addon_site_settings(
    addon_name: str,
    version: str,
    user: CurrentUser,
    site_id: SiteID,
) -> dict[str, Any]:
    """Return the JSON schema of the addon site settings."""

    if (addon := AddonLibrary.addon(addon_name, version)) is None:
        raise NotFoundException(f"Addon {addon_name} {version} not found")

    model = addon.get_site_settings_model()

    if model is None:
        logger.error(f"No site settings schema for addon {addon_name}")
        return {}

    data = {}
    query = """
        SELECT data FROM site_settings
        WHERE site_id = $1 AND addon_name = $2
        AND addon_version = $3 AND user_name = $4
    """
    res = await Postgres.fetchrow(query, site_id, addon_name, version, user.name)
    if res:
        data = res["data"]

    # use model to include defaults
    return model(**data).model_dump(by_alias=True)


@router.put("/{addon_name}/{version}/siteSettings", status_code=204)
async def set_addon_site_settings(
    payload: dict[str, Any],
    addon_name: str,
    version: str,
    user: CurrentUser,
    site_id: SiteID,
) -> EmptyResponse:
    if (addon := AddonLibrary.addon(addon_name, version)) is None:
        raise NotFoundException(f"Addon {addon_name} {version} not found")

    model = addon.get_site_settings_model()

    if model is None:
        logger.error(f"No site settings schema for addon {addon_name}")
        return EmptyResponse()

    try:
        data = model(**payload)
    except ValidationError as e:
        raise BadRequestException(
            "Invalid settings", errors=format_validation_errors(e.errors())
        ) from e

    await Postgres.execute(
        """
        INSERT INTO site_settings (addon_name, addon_version, site_id, user_name, data)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (addon_name, addon_version, site_id, user_name)
        DO UPDATE SET data = $5
        """,
        addon_name,
        version,
        site_id,
        user.name,
        data.model_dump(),
    )

    return EmptyResponse()

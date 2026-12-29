import copy
from typing import Any, Literal

from ayon_server.addons import AddonLibrary, BaseServerAddon
from ayon_server.exceptions import NotFoundException
from ayon_server.lib.postgres import Postgres
from ayon_server.models.field_info import get_field_extra
from ayon_server.settings import BaseSettingsModel
from ayon_server.settings.common import _merge_overrides
from ayon_server.settings.set_addon_settings import set_addon_settings
from ayon_server.types import Field, OPModel
from ayon_server.utils import dict_remove_path


async def get_settings_source_addon(
    addon_name: str,
    addon_version: str,
    as_version: str | None = None,
    *,
    project_name: str | None = None,
    require_stored: bool = True,
) -> BaseServerAddon:
    """Return the addon to read stored settings of `addon_version` from.

    When `addon_version` is installed, that addon is returned. When it is
    not installed (its package was removed, but its settings are still in
    the database), the settings can still be read as an installed
    `as_version`: defaults and the override conversion then come from the
    target addon, and the source version only selects the stored rows.
    For that case a shallow copy of the target addon is returned, with its
    version set to `addon_version`. It is only used for reading.

    A version that is not installed must have settings stored in the studio
    or in `project_name`, unless `require_stored` is False.
    """

    try:
        return AddonLibrary.addon(addon_name, addon_version)
    except NotFoundException:
        if not as_version or as_version == addon_version:
            raise

    source_addon = copy.copy(AddonLibrary.addon(addon_name, as_version))
    source_addon.version = addon_version

    if require_stored:
        conds = "WHERE addon_name = $1 AND addon_version = $2"
        query = f"SELECT 1 FROM public.settings {conds}"
        if project_name:
            for table in ("settings", "project_site_settings"):
                query += f" UNION ALL SELECT 1 FROM project_{project_name}.{table} "
                query += conds
        if not await Postgres.fetchrow(f"{query} LIMIT 1", addon_name, addon_version):
            raise NotFoundException(
                f"Addon {addon_name} {addon_version} is not installed "
                "and has no stored settings"
            )

    return source_addon


class ModifyOverridesRequestModel(OPModel):
    action: Literal["delete", "pin"] = Field(..., title="Action")
    path: list[str] = Field(..., title="Path")


# Scope of a field without an explicit scope (or of its parent)
DEFAULT_SCOPE = ["studio", "project"]

PinLevel = Literal["studio", "project", "site"]


def _field_scope(
    model: BaseSettingsModel, key: str, parent_scope: list[str]
) -> list[str]:
    """Return the scope of a field. Fields without a scope inherit it."""
    scope = get_field_extra(type(model).model_fields[key]).get("scope")
    return scope if isinstance(scope, list) else parent_scope


def _get_pins(
    model: BaseSettingsModel,
    path: list[str],
    level: PinLevel,
    scope: list[str] = DEFAULT_SCOPE,
) -> dict[str, Any]:
    """Return the current value of the field at the given path as overrides.

    An empty path pins all fields of the model. Groups, lists and scalars
    are pinned as a whole, even if the path points inside of them. Fields
    whose scope does not include the level are skipped with their children.
    """
    pins: dict[str, Any] = {}
    data = model.model_dump()
    for key in path[:1] or type(model).model_fields:
        if key not in type(model).model_fields:
            raise KeyError(f"{key} is not present in {model}")
        field_scope = _field_scope(model, key, scope)
        if level not in field_scope:
            continue
        value = getattr(model, key)
        if isinstance(value, BaseSettingsModel):
            child_path = [] if value._isGroup else path[1:]
            if child := _get_pins(value, child_path, level, field_scope):
                pins[key] = child
        else:
            pins[key] = data[key]
    return pins


async def remove_override(
    addon_name: str,
    addon_version: str,
    path: list[str],
    variant: str = "production",
    project_name: str | None = None,
    user_name: str | None = None,
):
    if (addon := AddonLibrary.addon(addon_name, addon_version)) is None:
        raise NotFoundException(f"Addon {addon_name} {addon_version} not found")

    # TODO: ensure the path is not a part of a group

    if project_name:
        overrides = await addon.get_project_overrides(project_name, variant=variant)
    else:
        overrides = await addon.get_studio_overrides(variant=variant)

    dict_remove_path(overrides, path)

    await set_addon_settings(
        addon_name,
        addon_version,
        overrides,
        variant=variant,
        project_name=project_name,
        user_name=user_name,
    )


async def pin_override(
    addon_name: str,
    addon_version: str,
    path: list[str],
    variant: str = "production",
    project_name: str | None = None,
    user_name: str | None = None,
):
    if (addon := AddonLibrary.addon(addon_name, addon_version)) is None:
        raise NotFoundException(f"Addon {addon_name} {addon_version} not found")

    if project_name:
        overrides = await addon.get_project_overrides(project_name, variant=variant)
        settings = await addon.get_project_settings(project_name, variant=variant)
    else:
        overrides = await addon.get_studio_overrides(variant=variant)
        settings = await addon.get_studio_settings(variant=variant)

    if not settings:
        return

    level: PinLevel = "project" if project_name else "studio"
    pinned = _merge_overrides(overrides, _get_pins(settings, path, level))
    if pinned == overrides:
        return

    await set_addon_settings(
        addon_name,
        addon_version,
        pinned,
        variant=variant,
        project_name=project_name,
        user_name=user_name,
    )


# Site overrides
# They are slightly different so we rather duplicate some code than
# make it more complex


async def remove_site_override(
    addon_name: str,
    addon_version: str,
    project_name: str,
    site_id: str,
    user_name: str,
    path: list[str],
):
    if (addon := AddonLibrary.addon(addon_name, addon_version)) is None:
        raise NotFoundException(f"Addon {addon_name} {addon_version} not found")

    overrides = await addon.get_project_site_overrides(project_name, user_name, site_id)

    dict_remove_path(overrides, path)

    await set_addon_settings(
        addon_name,
        addon_version,
        overrides,
        project_name=project_name,
        site_id=site_id,
        user_name=user_name,
    )


async def pin_site_override(
    addon_name: str,
    addon_version: str,
    project_name: str,
    site_id: str,
    user_name: str,
    path: list[str],
):
    if (addon := AddonLibrary.addon(addon_name, addon_version)) is None:
        raise NotFoundException(f"Addon {addon_name} {addon_version} not found")

    overrides = await addon.get_project_site_overrides(project_name, user_name, site_id)
    settings = await addon.get_project_site_settings(project_name, user_name, site_id)

    if not settings:
        return

    pinned = _merge_overrides(overrides, _get_pins(settings, path, "site"))
    if pinned == overrides:
        return

    await set_addon_settings(
        addon_name,
        addon_version,
        pinned,
        project_name=project_name,
        site_id=site_id,
        user_name=user_name,
    )

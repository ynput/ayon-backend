import copy
from typing import Any, Literal

from ayon_server.addons import AddonLibrary, BaseServerAddon
from ayon_server.exceptions import NotFoundException
from ayon_server.lib.postgres import Postgres
from ayon_server.settings import BaseSettingsModel
from ayon_server.settings.set_addon_settings import set_addon_settings
from ayon_server.types import Field, OPModel
from ayon_server.utils import dict_remove_path


def get_settings_source_addon(
    addon_name: str,
    addon_version: str,
    as_version: str | None = None,
) -> BaseServerAddon:
    """Return the addon to read stored settings of `addon_version` from.

    When `addon_version` is installed, that addon is returned. When it is
    not installed (its package was removed, but its settings are still in
    the database), the settings can still be read as an installed
    `as_version`: defaults and the override conversion then come from the
    target addon, and the source version only selects the stored rows.
    For that case a shallow copy of the target addon is returned, with its
    version set to `addon_version`. It is only used for reading.
    """

    if (addon := AddonLibrary.addon(addon_name, addon_version)) is not None:
        return addon

    if as_version and as_version != addon_version:
        target_addon = AddonLibrary.addon(addon_name, as_version)
        if target_addon is not None:
            source_addon = copy.copy(target_addon)
            source_addon.version = addon_version
            return source_addon

    raise NotFoundException(f"Addon {addon_name} {addon_version} not found")


async def get_stored_settings_versions(
    addon_name: str,
    project_name: str | None = None,
) -> list[str]:
    """Return addon versions that have stored overrides in the database.

    Studio overrides are always included, project overrides of the given
    project too when `project_name` is set.
    """

    query = """
        SELECT DISTINCT addon_version FROM public.settings
        WHERE addon_name = $1
    """
    if project_name:
        query += f"""
            UNION
            SELECT DISTINCT addon_version FROM project_{project_name}.settings
            WHERE addon_name = $1
        """
    try:
        rows = await Postgres.fetch(query, addon_name)
    except Postgres.UndefinedTableError:
        raise NotFoundException(f"Project {project_name} does not exist") from None
    return [row["addon_version"] for row in rows]


class ModifyOverridesRequestModel(OPModel):
    action: Literal["delete", "pin"] = Field(..., title="Action")
    path: list[str] = Field(..., title="Path")


def _pin_model(model: BaseSettingsModel, target: dict[str, Any]) -> None:
    """Pin all fields of a non-group model to the target overrides.

    Non-group submodels are crawled recursively, everything else
    (groups, lists, scalars) is pinned as a whole.
    """
    data = model.model_dump()
    for key in type(model).model_fields:
        value = getattr(model, key)
        if isinstance(value, BaseSettingsModel) and not value._isGroup:
            if not isinstance(target.get(key), dict):
                target[key] = {}
            _pin_model(value, target[key])
        else:
            target[key] = data[key]


def _pin_path(
    settings: BaseSettingsModel,
    overrides: dict[str, Any],
    path: list[str],
) -> None:
    """Pin the current value of the field at the given path to overrides."""
    c_field: Any = settings
    c_overr = overrides

    for key in path:
        if not isinstance(c_field, BaseSettingsModel) or (
            key not in type(c_field).model_fields
        ):
            raise KeyError(f"{key} is not present in {c_field}")

        parent = c_field
        c_field = getattr(c_field, key)
        if isinstance(c_field, BaseSettingsModel) and not c_field._isGroup:
            if not isinstance(c_overr.get(key), dict):
                c_overr[key] = {}
            c_overr = c_overr[key]
            continue

        # Groups, lists and scalars are pinned as a whole
        c_overr[key] = parent.model_dump()[key]
        return

    # Path points to a non-group model: pin all its children
    _pin_model(c_field, c_overr)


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

    _pin_path(settings, overrides, path)

    await set_addon_settings(
        addon_name,
        addon_version,
        overrides,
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

    _pin_path(settings, overrides, path)

    await set_addon_settings(
        addon_name,
        addon_version,
        overrides,
        project_name=project_name,
        site_id=site_id,
        user_name=user_name,
    )

import copy
from typing import Any, Literal

from ayon_server.addons import AddonLibrary, BaseServerAddon
from ayon_server.exceptions import NotFoundException
from ayon_server.lib.postgres import Postgres
from ayon_server.models.field_info import get_field_extra
from ayon_server.settings import BaseSettingsModel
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


def _pin_model(
    model: BaseSettingsModel,
    target: dict[str, Any],
    level: PinLevel,
    scope: list[str],
) -> None:
    """Pin all fields of a non-group model to the target overrides.

    Non-group submodels are crawled recursively, everything else
    (groups, lists, scalars) is pinned as a whole. Fields whose scope
    does not include the target level are skipped with their children.
    """
    data = model.model_dump()
    for key in type(model).model_fields:
        field_scope = _field_scope(model, key, scope)
        if level not in field_scope:
            continue
        value = getattr(model, key)
        if isinstance(value, BaseSettingsModel) and not value._isGroup:
            child = target.get(key)
            if not isinstance(child, dict):
                child = {}
            _pin_model(value, child, level, field_scope)
            if child:
                target[key] = child
        else:
            target[key] = data[key]


def _pin_path(
    settings: BaseSettingsModel,
    overrides: dict[str, Any],
    path: list[str],
    level: PinLevel,
) -> None:
    """Pin the current value of the field at the given path to overrides.

    Fields whose scope does not include the target level are not pinned,
    neither are their children.
    """
    c_field: Any = settings
    c_scope = DEFAULT_SCOPE
    # Branches replaced below: (overrides, key, had the key, previous value)
    created: list[tuple[dict[str, Any], str, bool, Any]] = []
    c_overr = overrides

    for key in path:
        if not isinstance(c_field, BaseSettingsModel) or (
            key not in type(c_field).model_fields
        ):
            raise KeyError(f"{key} is not present in {c_field}")

        parent = c_field
        c_scope = _field_scope(parent, key, c_scope)
        if level not in c_scope:
            break
        c_field = getattr(c_field, key)
        if isinstance(c_field, BaseSettingsModel) and not c_field._isGroup:
            if not isinstance(c_overr.get(key), dict):
                created.append((c_overr, key, key in c_overr, c_overr.get(key)))
                c_overr[key] = {}
            c_overr = c_overr[key]
            continue

        # Groups, lists and scalars are pinned as a whole
        c_overr[key] = parent.model_dump()[key]
        break
    else:
        # Path points to a non-group model: pin all its children
        _pin_model(c_field, c_overr, level, c_scope)

    # When nothing was pinned, revert the branches replaced above
    for target, key, existed, previous in reversed(created):
        if target[key]:
            break
        if existed:
            target[key] = previous
        else:
            del target[key]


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

    original = copy.deepcopy(overrides)
    _pin_path(settings, overrides, path, "project" if project_name else "studio")
    if overrides == original:
        return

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

    original = copy.deepcopy(overrides)
    _pin_path(settings, overrides, path, "site")
    if overrides == original:
        return

    await set_addon_settings(
        addon_name,
        addon_version,
        overrides,
        project_name=project_name,
        site_id=site_id,
        user_name=user_name,
    )

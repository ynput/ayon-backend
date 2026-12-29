from fastapi import APIRouter, BackgroundTasks
from pydantic import Field, ValidationError

from ayon_server.api.dependencies import AttributeName, CurrentUser
from ayon_server.api.responses import EmptyResponse
from ayon_server.attributes.fix_attribute_values import fix_attribute_values
from ayon_server.attributes.models import (
    AttributeModel,
    AttributePatchModel,
    AttributePutModel,
)
from ayon_server.attributes.validate_attribute_data import validate_attribute_data
from ayon_server.entities.core.attrib import attribute_library
from ayon_server.entity_search import indexed_attributes, mark_attributes_outdated
from ayon_server.events import EventStream
from ayon_server.exceptions import ForbiddenException, NotFoundException
from ayon_server.helpers.hierarchy_cache import invalidate_hierarchy_cache
from ayon_server.helpers.project_list import get_project_list
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_traceback
from ayon_server.types import OPModel

router = APIRouter(prefix="/attributes", tags=["Attributes"])


class GetAttributeListModel(OPModel):
    attributes: list[AttributeModel] = Field(
        default_factory=list,
        title="Attributes configuration",
    )


class SetAttributeListModel(GetAttributeListModel):
    delete_missing: bool = Field(
        False,
        title="Delete missing",
        description="Delete custom attributes not included"
        "in the payload from the database.",
    )


async def save_attribute(attribute: AttributeModel) -> None:
    """Save attribute configuration to the database.

    Additionally performs validation of the attribute data.
    Call `apply_attribute_changes` after saving to apply the changes.
    """
    query = """
    INSERT INTO attributes
    (name, position, scope, data)
    VALUES ($1, $2, $3, $4)
    ON CONFLICT (name)
    DO UPDATE SET position = $2, scope = $3, data = $4
    """

    validate_attribute_data(attribute.name, attribute.data)

    await Postgres.execute(
        query,
        attribute.name,
        attribute.position,
        attribute.scope,
        attribute.data.model_dump(exclude_none=True),
    )


async def apply_attribute_changes(
    user_name: str,
    background_tasks: BackgroundTasks | None = None,
) -> None:
    """Apply the changed attribute configuration.

    The attribute library is reloaded on this instance immediately,
    so the changes are available when the request is finished.
    `server.attributes_updated` event then triggers the reload
    on all other instances (the reload is a no-op on this one).

    Stored values of the attributes, whose definitions changed, are fixed
    in the background (see `fix_attribute_values`), as is marking the search
    rows outdated when the set of searchable attributes changes (a no-op
    otherwise; `changed` does not include deleted attributes).
    """
    indexed_before = indexed_attributes()
    changed = await attribute_library.reload()
    if background_tasks is not None:
        background_tasks.add_task(mark_attributes_outdated, indexed_before)
    else:
        await mark_attributes_outdated(indexed_before)
    if changed and background_tasks is not None:
        background_tasks.add_task(fix_attribute_values, attribute_names=sorted(changed))
    await EventStream.dispatch(
        "server.attributes_updated",
        description="Attribute configuration changed",
        user=user_name,
    )


# empty if the library is not loaded yet: the first reload then invalidates once
_folder_defaults = attribute_library.not_inherited_defaults("folder")


async def _invalidate_folder_lists() -> None:
    """Drop the cached folder lists when the folder defaults they include change.

    Runs on every instance after its reload (`changed` does not include
    default-only changes), so no instance rebuilds them with the old defaults
    after the last invalidation. Errors are logged by the reload.
    """
    global _folder_defaults
    defaults = attribute_library.not_inherited_defaults("folder")
    if defaults == _folder_defaults:
        return
    _folder_defaults = defaults
    for project in await get_project_list(with_skeleton=True):
        await invalidate_hierarchy_cache(project.name)


attribute_library.on_reload(_invalidate_folder_lists)


def list_attributes() -> list[AttributeModel]:
    """Return a list of attributes and their configuration.

    The attribute library holds the current attributes (it is reloaded
    whenever they change). Attributes with invalid configuration are skipped.
    """
    result = []
    for row in attribute_library.info_data:
        try:
            result.append(AttributeModel(**row))
        except ValidationError:
            log_traceback(f"Invalid attribute configuration: {row.get('name')}")
    return result


async def remove_attribute(name: str):
    query = "DELETE FROM attributes WHERE name = $1"
    await Postgres.execute(query, name)


#
# REST endpoints
#


@router.get("")
async def get_attribute_list(user: CurrentUser) -> GetAttributeListModel:
    """Return a list of attributes and their configuration."""

    attributes = list_attributes()
    return GetAttributeListModel(attributes=attributes)


@router.put("", status_code=204)
async def set_attribute_list(
    payload: SetAttributeListModel,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> EmptyResponse:
    """
    Set the attribute configuration for all (or ao of) attributes
    """

    if not user.is_admin:
        raise ForbiddenException("Only administrators are allowed to modify attributes")

    new_attributes = payload.attributes
    new_names = [attribute.name for attribute in new_attributes]

    # Validate all attributes before changing anything,
    # and save them at once, so a failure does not leave partial changes
    for attr in new_attributes:
        validate_attribute_data(attr.name, attr.data)

    async with Postgres.transaction():
        # Delete deleted
        if payload.delete_missing:
            await Postgres.execute(
                """
                DELETE FROM attributes
                WHERE builtin IS NOT TRUE
                AND NOT name = ANY($1)
                """,
                new_names,
            )

        for attr in new_attributes:
            await save_attribute(attr)

    await apply_attribute_changes(user.name, background_tasks)
    return EmptyResponse()


@router.get("/{attribute_name}")
async def get_attribute_config(
    user: CurrentUser, attribute_name: AttributeName
) -> AttributeModel:
    """Return the configuration for a single attribute."""

    query = "SELECT * FROM attributes WHERE name = $1"
    async for row in Postgres.iterate(query, attribute_name):
        return AttributeModel(**row)
    raise NotFoundException(f"Attribute {attribute_name} not found")


@router.put("/{attribute_name}", status_code=204)
async def set_attribute_config(
    payload: AttributePutModel,
    user: CurrentUser,
    attribute_name: AttributeName,
    background_tasks: BackgroundTasks,
) -> EmptyResponse:
    """Update attribute configuration"""
    if not user.is_admin:
        raise ForbiddenException("Only administrators are allowed to modify attributes")
    attribute = AttributeModel(name=attribute_name, **payload.model_dump())
    await save_attribute(attribute)
    await apply_attribute_changes(user.name, background_tasks)
    return EmptyResponse()


@router.patch("/{attribute_name}", status_code=204)
async def patch_attribute_config(
    payload: AttributePatchModel,
    user: CurrentUser,
    attribute_name: AttributeName,
    background_tasks: BackgroundTasks,
) -> EmptyResponse:
    """Partially update attribute configuration"""

    attribute = await get_attribute_config(user, attribute_name)

    patch_payload = payload.model_dump(exclude_unset=True)
    patch_data = patch_payload.pop("data", {})

    if "scope" in patch_payload or any(
        k in patch_data
        for k in (
            "type",
            "default",
            "gt",
            "ge",
            "lt",
            "le",
            "regex",
            "min_length",
            "max_length",
            "min_items",
            "max_items",
            "inherit",
            "widget",
            "widget_settings",
        )
    ):
        if not user.is_admin:
            raise ForbiddenException(
                "Only administrators are allowed to modify attribute configuration"
            )

    if not user.is_manager:
        raise ForbiddenException(
            "Only managers are allowed to modify attribute metadata"
        )

    for key, value in patch_payload.items():
        setattr(attribute, key, value)

    for key, value in patch_data.items():
        setattr(attribute.data, key, value)

    await save_attribute(attribute)
    await apply_attribute_changes(user.name, background_tasks)
    return EmptyResponse()


@router.delete("/{attribute_name}", status_code=204)
async def delete_attribute(
    user: CurrentUser,
    attribute_name: AttributeName,
    background_tasks: BackgroundTasks,
) -> EmptyResponse:
    if not user.is_admin:
        raise ForbiddenException("Only administrators are allowed to delete attributes")

    await remove_attribute(attribute_name)
    await apply_attribute_changes(user.name, background_tasks)
    return EmptyResponse()

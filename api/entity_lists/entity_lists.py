from typing import Any

from fastapi import Query

from ayon_server.api.dependencies import (
    AllowGuests,
    CurrentUser,
    EntityListID,
    ProjectName,
)
from ayon_server.api.responses import EmptyResponse
from ayon_server.entity_lists.duplicate_entity_list import (
    duplicate_entity_list as create_entity_list_copy,
)
from ayon_server.entity_lists.entity_list import EntityList
from ayon_server.entity_lists.models import (
    EntityListDuplicatePostModel,
    EntityListModel,
    EntityListPatchModel,
    EntityListPostModel,
    EntityListSummary,
)
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.lib.postgres import Postgres
from ayon_server.utils import create_uuid, dict_patch

from .router import router


@router.post("/lists", status_code=201)
async def create_entity_list(
    user: CurrentUser,
    project_name: ProjectName,
    payload: EntityListPostModel,
) -> EntityListSummary:
    """Create a new entity list.

    When passing list item, position field will be ignored and instead,
    the position will be determined by the order of the items in the list.
    """

    list_id = payload.id or create_uuid()

    if not payload.label:
        raise BadRequestException("Label is required")

    if not payload.entity_list_type:
        raise BadRequestException("Entity list type is required")

    async with Postgres.transaction():
        await Postgres.set_project_schema(project_name)
        entity_list = await EntityList.construct(
            project_name,
            payload.entity_type,
            payload.label,
            id=list_id,
            entity_list_type=payload.entity_list_type,
            entity_list_folder_id=payload.entity_list_folder_id,
            template=payload.template,
            access=payload.access,
            attrib=payload.attrib,
            active=payload.active if payload.active is not None else True,
            owner=payload.owner,
            data=payload.data,
            tags=payload.tags,
            user=user,
        )

        for item in payload.items:
            await entity_list.add(
                item.entity_id,
                id=item.id,
                position=item.position,
                label=item.label,
                attrib=item.attrib,
                data=item.data,
                tags=item.tags,
            )

        return await entity_list.save()


@router.patch("/lists/{entity_list_id}")
async def update_entity_list(
    user: CurrentUser,
    project_name: ProjectName,
    entity_list_id: EntityListID,
    payload: EntityListPatchModel,
) -> EmptyResponse:
    """Update entity list metadata"""

    async with Postgres.transaction():
        await Postgres.set_project_schema(project_name)
        entity_list = await EntityList.load(
            project_name, entity_list_id, user=user, for_update=True
        )
        await entity_list.ensure_can_admin()

        payload_dict = payload.model_dump(exclude_unset=True)

        for key, value in payload_dict.items():
            if not hasattr(entity_list.payload, key):
                continue
            if isinstance(value, dict) and key != "access":
                nval = dict_patch(getattr(entity_list.payload, key), value)
                setattr(entity_list.payload, key, nval)
            else:
                setattr(entity_list.payload, key, value)

        await entity_list.save()

    return EmptyResponse()


def dict_keep_keys(d: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k in keys}


@router.get("/lists/{entity_list_id}", dependencies=[AllowGuests])
async def get_entity_list(
    user: CurrentUser,
    project_name: ProjectName,
    entity_list_id: EntityListID,
    metadata_only: bool = Query(False, description="When true, only return metadata"),
) -> EntityListModel:
    """Get entity list

    This is for testing only. Since lists could be huge,
    it is not recommended to get them using this endpoint,

    Use GraphQL API to get the list items instead.
    """

    if user.is_guest and metadata_only is False:
        # for guest users, we only allow metadata only requests
        raise ForbiddenException("Guest users can only request metadata only")

    entity_list = await EntityList.load(
        project_name,
        entity_list_id,
        user=user,
        with_items=not metadata_only,
    )
    # we don't need to check for permissions here,
    # as this is handled in the load method
    payload = entity_list.payload

    if user.is_guest:
        # remove sensitive information for guest users
        payload.attrib = {}
        payload.access = dict_keep_keys(
            payload.access or {}, "__guests__", f"guest:{user.attrib.email}"
        )
        payload.owner = None
        payload.created_by = None
        payload.updated_by = None

        guest_activity_category = None

        if (
            guest_access := user.get_guest_access(
                type="entityList",
                project_name=project_name,
                id=entity_list_id,
            )
        ) is not None:
            guest_activity_category = guest_access.get("activityCategory")
        else:
            guest_activity_category = payload.data.get(
                "guestActivityCategories", {}
            ).get(user.attrib.email)
        payload.data = {}
        if guest_activity_category and guest_activity_category.strip():
            payload.data["guestActivityCategories"] = {
                user.attrib.email: guest_activity_category.strip()
            }

    payload.data.pop("publicLinks", None)
    return payload


@router.post("/lists/{entity_list_id}/duplicate", status_code=201)
async def duplicate_entity_list(
    user: CurrentUser,
    project_name: ProjectName,
    entity_list_id: EntityListID,
    payload: EntityListDuplicatePostModel | None = None,
) -> EntityListSummary:
    """Create a copy of an entity list

    The copy keeps the type, attributes, template, tags, data (including
    custom list attribute definitions), access of users, teams and access
    groups, and all items in the same order.

    It does not keep the ids, owner and creation info (the copy is owned
    by the current user), guest access, public links and the active flag
    (the copy is always active).

    Anyone who can read the source list can duplicate it.
    """

    payload = payload or EntityListDuplicatePostModel()

    async with Postgres.transaction():
        await Postgres.set_project_schema(project_name)
        # reading permissions are checked by the load method
        source = await EntityList.load(project_name, entity_list_id, user=user)
        return await create_entity_list_copy(
            project_name,
            source,
            user,
            label=payload.label,
            id=payload.id,
            entity_list_folder_id=payload.entity_list_folder_id,
            use_source_folder="entity_list_folder_id" not in payload.model_fields_set,
        )


@router.delete("/lists/{entity_list_id}")
async def delete_entity_list(
    user: CurrentUser,
    project_name: ProjectName,
    entity_list_id: EntityListID,
) -> EmptyResponse:
    """Delete entity list from the database"""

    async with Postgres.transaction():
        await Postgres.set_project_schema(project_name)
        entity_list = await EntityList.load(
            project_name, entity_list_id, user=user, for_update=True
        )
        await entity_list.ensure_can_admin()
        await entity_list.delete()

    return EmptyResponse()


@router.post("/lists/{entity_list_id}/materialize")
async def materialize_entity_list(
    user: CurrentUser,
    project_name: ProjectName,
    entity_list_id: EntityListID,
) -> EntityListSummary:
    """Materialize an entity list."""

    async with Postgres.transaction():
        await Postgres.set_project_schema(project_name)
        entity_list = await EntityList.load(
            project_name, entity_list_id, user=user, for_update=True
        )
        await entity_list.ensure_can_admin()
        await entity_list.materialize()
        return await entity_list.save()

"""Create an activity.

This module exports just one function: create_activity, that creates
an activity record in the database for the given entity including
all necessary references to other entities and users.
"""

__all__ = ["create_activity"]

import datetime
from functools import partial
from typing import Any

from ayon_server.activities.activity_categories import ActivityCategories
from ayon_server.activities.inbox import (
    ActivityNotification,
    dispatch_inbox_messages,
    route_notification,
)
from ayon_server.activities.models import (
    DO_NOT_TRACK_ACTIVITIES,
    ActivityOrigin,
    ActivityReferenceModel,
    ActivityType,
)
from ayon_server.activities.parents import get_parents_from_entity
from ayon_server.activities.references import get_references_from_entity
from ayon_server.activities.utils import (
    MAX_BODY_LENGTH,
    extract_mentions,
    is_body_with_checklist,
    process_activity_files,
)
from ayon_server.activities.watchers.watcher_list import get_watcher_list
from ayon_server.entities import UserEntity
from ayon_server.entities.core import ProjectLevelEntity
from ayon_server.entities.project import ProjectEntity
from ayon_server.entity_search import entity_indexer
from ayon_server.events.eventstream import EventStream
from ayon_server.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from ayon_server.helpers.hierarchy_cache import invalidate_hierarchy_cache
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from ayon_server.utils import create_uuid

restricted_activity_types = ["comment", "reviewable", "version.review"]


async def create_activity(
    entity: ProjectLevelEntity,
    activity_type: ActivityType,
    body: str,
    *,
    tags: list[str] | None = None,
    files: list[str] | None = None,
    activity_id: str | None = None,
    user: UserEntity | None = None,
    user_name: str | None = None,  # deprecated, use user instead
    extra_references: list[ActivityReferenceModel] | None = None,
    data: dict[str, Any] | None = None,
    timestamp: datetime.datetime | None = None,
    sender: str | None = None,
    sender_type: str | None = None,
    bump_entity_updated_at: bool = False,
    create_events: bool = True,
) -> str:
    """Create an activity.

    extra_references is an optional list of references to entities and users.
    They are autopopulated based on the activity body and the current
    user if not provided.
    """

    if (
        user is None
        and user_name is not None
        and activity_type in restricted_activity_types  # we need acl for these
    ):
        user = await UserEntity.load(user_name)

    if user_name is None and user is not None:
        user_name = user.name

    if (
        user is not None
        and activity_type in restricted_activity_types
        and not user.is_manager
        and not user.is_guest  # guest permissions are checked in the endpoint
    ):
        # Check if the user can create enity activities for the given entity

        perms = user.permissions(project_name=entity.project_name)
        if perms.activities.enabled:
            if activity_type not in perms.activities.activities:
                raise ForbiddenException(
                    f"You don't have permission to create {activity_type}"
                )

    if timestamp is None:
        timestamp = datetime.datetime.now(datetime.UTC)

    if len(body) > MAX_BODY_LENGTH:
        raise BadRequestException(f"{activity_type.capitalize()} body is too long")

    project_name: str = entity.project_name
    entity_type: str = entity.entity_type
    entity_id: str = entity.id

    data = data or {}

    # Origin object (for displaying in mentions etc)

    origin: ActivityOrigin = {
        "type": entity_type,
        "id": entity_id,
        "name": entity.name,
    }
    if entity_type == "task":
        origin["subtype"] = entity.task_type  # type: ignore
    elif entity_type == "folder":
        origin["subtype"] = entity.folder_type  # type: ignore
    elif entity_type == "product":
        origin["subtype"] = entity.product_type  # type: ignore

    if hasattr(entity, "label"):
        origin["label"] = entity.label
    data["origin"] = origin

    try:
        data["parents"] = await get_parents_from_entity(entity)
    except Postgres.UndefinedTableError as e:
        raise NotFoundException(
            f"Unable to get references. Project {project_name} no longer exists"
        ) from e

    if activity_type == "comment" and is_body_with_checklist(body):
        data["hasChecklist"] = True

    #
    # Extract references
    #

    # Origin is always present. Activity is always created for a single entity.

    references: set[ActivityReferenceModel] = set(extra_references or [])

    references.add(
        ActivityReferenceModel(
            entity_id=entity_id,
            entity_type=entity_type,
            entity_name=None,
            reference_type="origin",
        )
    )

    if user_name:
        if (not user) or (not user.is_guest):
            references.add(
                ActivityReferenceModel(
                    entity_type="user",
                    entity_name=user_name,
                    reference_type="author",
                    entity_id=None,
                )
            )
        data["author"] = user_name
        if user and user.is_guest and not user.data.get("isProjectGuest"):
            # for anonymous guest, extract the full name and store it
            # in data as well
            data["authorFullName"] = user.attrib.fullName

    references.update(await extract_mentions(body, project_name))
    roles: dict[str, str] = {}
    if activity_type not in ["watch", "attrib.change"]:
        # We don't need to collect additional references for watch activities
        # As they only apply to the entity itself

        # Add watchers first (as they are more important than mentions)
        watcher_list = await get_watcher_list(entity)
        for watcher in watcher_list:
            references.add(
                ActivityReferenceModel(
                    entity_type="user",
                    entity_name=watcher,
                    reference_type="watching",
                    entity_id=None,
                )
            )

        # Add related entities references
        try:
            related = await get_references_from_entity(entity)
        except Postgres.UndefinedTableError as e:
            raise NotFoundException(
                f"Unable to get references. Project {project_name} no longer exists"
            ) from e
        references.update(related)
        # A user has one reference: a mention or watching wins over the relation
        for ref in related:
            if ref.entity_type == "user" and ref.entity_name and ref.data.get("role"):
                roles[ref.entity_name] = ref.data["role"]

    #
    # Create the activity
    #

    if not activity_id:
        activity_id = create_uuid()

    #
    # Add files
    #

    if files is not None:
        data["files"] = await process_activity_files(project_name, files)

    #
    # How the users are notified: decided now, kept on their references
    #

    user_references = {
        ref.entity_name: ref.reference_type
        for ref in references
        if ref.entity_type == "user"
        and ref.entity_name
        and ref.reference_type != "author"
    }
    routes = (
        await route_notification(
            ActivityNotification(
                project_name=project_name,
                activity_id=activity_id,
                activity_type=activity_type,
                author=user_name,
                recipients=user_references,
                roles={n: r for n, r in roles.items() if n in user_references},
                origin=origin,
            )
        )
        if user_references
        else {}
    )
    for ref in references:
        if ref.entity_type != "user" or ref.reference_type == "author":
            continue
        route = routes.get(ref.entity_name or "")
        if route is not None and route.important is not None:
            ref.data["important"] = route.important

    query = f"""
        INSERT INTO project_{project_name}.activities
        (id, activity_type, body, tags, data, created_at, updated_at)
        VALUES
        ($1, $2, $3, $4, $5, $6, $6)
    """

    async with Postgres.transaction():
        tags = tags or []
        try:
            await Postgres.execute(
                query,
                activity_id,
                activity_type,
                body,
                tags,
                data,
                timestamp,
            )
        except Postgres.UndefinedTableError as e:
            raise NotFoundException(
                f"Unable to create activity. Project {project_name} no longer exists"
            ) from e

        if activity_type == "comment":
            await entity_indexer.enqueue(project_name, "comment", activity_id)

        if files is not None:
            try:
                await Postgres.execute(
                    f"""
                    UPDATE project_{project_name}.files
                    SET
                        activity_id = $1,
                        updated_at = NOW()
                    WHERE id = ANY($2)
                    """,
                    activity_id,
                    files,
                )
            except Postgres.UndefinedTableError as e:
                raise NotFoundException(
                    f"Unable to update files. Project {project_name} no longer exists"
                ) from e

        st_ref = await Postgres.prepare(
            f"""
            INSERT INTO project_{project_name}.activity_references
            (
                id,
                activity_id,
                reference_type,
                entity_type,
                entity_id,
                entity_name,
                data,
                created_at,
                updated_at
            )
            VALUES
            ($1, $2, $3, $4, $5, $6, $7, $8, $8)
            ON CONFLICT (activity_id, reference_type, entity_id, entity_name)
            DO UPDATE SET data = EXCLUDED.data
        """
        )

        try:
            await st_ref.executemany(
                ref.insertable_tuple(activity_id, timestamp) for ref in references
            )
        except Postgres.UndefinedTableError as e:
            raise NotFoundException(
                f"Unable to create references. Project {project_name} no longer exists"
            ) from e

        # bump entity updated_at timestamp
        #
        # by default, this is not called - this is to avoid updates
        # of entities that just have been updated by operations etc.
        # we bump the updated_at timestamp only when the activity was
        # explicitly created by the user using [POST] /activities or
        # by uploading a file / reviewable
        #
        # If we try to bump the timestamp inside a transaction,
        # (e.g. during the operations list execution, we may still
        # be in a transaction where the row is locked for update.

        if bump_entity_updated_at:
            await Postgres.execute(
                f"""
                UPDATE project_{project_name}.{entity_type}s
                SET updated_at = $1
                WHERE id = $2
                """,
                timestamp,
                entity_id,
            )

        # Publishing reviewables must invalidate the hierarchy cache

        if activity_type == "reviewable":
            await Postgres.on_commit(lambda: invalidate_hierarchy_cache(project_name))

    # Notify the front-end about the new activity

    summary_references: list[dict[str, str]] = []
    for ref in references:
        if ref.entity_id:
            summary_references.append(
                {
                    "entity_id": ref.entity_id,
                    "entity_type": ref.entity_type,
                    "reference_type": ref.reference_type,
                }
            )

    summary = {
        "activity_id": activity_id,
        "activity_type": activity_type,
        "references": summary_references,
    }
    event_payload = {
        "body": body,
    }

    if create_events:
        with logger.contextualize(activity_id=activity_id, activity_type=activity_type):
            await EventStream.dispatch(
                "activity.created",
                project=project_name,
                description=f"Created {activity_type} activity",
                summary=summary,
                store=activity_type not in DO_NOT_TRACK_ACTIVITIES,
                user=user_name,
                sender=sender,
                sender_type=sender_type,
                payload=event_payload,
            )

            # Send inbox notifications

            recipients: dict[str, str] = {}
            _prj: ProjectEntity | None = None
            for ref in references:
                if ref.entity_type != "user":
                    continue
                assert ref.entity_name is not None, (
                    "This should have been checked before"
                )
                if ref.reference_type == "author":
                    continue

                if category := data.get("category"):
                    category = str(category).strip()
                    if _prj is None:
                        _prj = await ProjectEntity.load(project_name)
                    try:
                        _usr = await UserEntity.load(ref.entity_name)
                    except NotFoundException:
                        # User does not exist, skip notification
                        continue
                    accessible_categories = (
                        await ActivityCategories.get_accessible_categories(
                            _usr,
                            project=_prj,
                        )
                    )
                    if category not in accessible_categories:
                        # Just for debugging purposes
                        # logger.trace(
                        #     f"Not notifying user {ref.entity_name} "
                        #     f"about activity {activity_id} "
                        #     f"due to inaccessible category '{category}'"
                        # )
                        continue

                recipients[ref.entity_name] = ref.reference_type

            if recipients:
                # We may be inside the transaction of the caller (operations):
                # tell the recipients when everything is committed.
                await Postgres.on_commit(
                    partial(
                        dispatch_inbox_messages,
                        project_name=project_name,
                        activity_id=activity_id,
                        activity_type=activity_type,
                        body=body,
                        recipients=recipients,
                        routes=routes,
                        origin=origin,
                        parents=data.get("parents") or [],
                        user_name=user_name,
                    )
                )

    return activity_id

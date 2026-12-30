import json
from datetime import datetime
from typing import Annotated

from ayon_server.activities.activity_categories import ActivityCategories
from ayon_server.activities.inbox import inbox_importance_condition
from ayon_server.entities import ProjectEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.graphql.connections import ActivitiesConnection
from ayon_server.graphql.edges import ActivityEdge
from ayon_server.graphql.nodes.activity import ActivityNode
from ayon_server.graphql.resolvers.common import (
    ARGAfter,
    ARGBefore,
    ARGFirst,
    ARGLast,
    argdesc,
    create_folder_access_list,
    folder_subtree_condition,
    resolve,
)
from ayon_server.graphql.resolvers.pagination import create_pagination
from ayon_server.graphql.types import Info
from ayon_server.sqlfilter import QueryFilter, build_filter
from ayon_server.types import (
    validate_name_list,
    validate_status_list,
    validate_type_name_list,
)
from ayon_server.utils import SQLTool

ACTIVITY_FEED_ALLOWED_KEYS = [
    "activity_type",
    "activity_data",
    "reference_type",
    "reference_data",
    "entity_type",
    "entity_name",
    "entity_id",
    "tags",
    "body",
    "active",
    "created_at",
    "updated_at",
    "reference_id",
    "activity_id",
    "entity_path",
    "creation_order",
]


def get_activity_entity_join(project_name: str) -> str:
    """Join the folder path, status, task type and product type of the entity
    each activity is on (`activity_entity`). Other entity types join nothing.
    """
    schema = f"project_{project_name}"
    return f"""
        LEFT JOIN LATERAL (
            SELECT e.path AS folder_path, f.status,
                NULL AS task_type, NULL AS product_type
            FROM {schema}.folders f
            JOIN {schema}.exported_attributes e ON e.folder_id = f.id
            WHERE activity_feed.entity_type = 'folder'
            AND f.id = activity_feed.entity_id
            UNION ALL
            SELECT e.path, t.status, t.task_type, NULL
            FROM {schema}.tasks t
            JOIN {schema}.exported_attributes e ON e.folder_id = t.folder_id
            WHERE activity_feed.entity_type = 'task'
            AND t.id = activity_feed.entity_id
            UNION ALL
            SELECT e.path, p.status, NULL, p.product_type
            FROM {schema}.products p
            JOIN {schema}.exported_attributes e ON e.folder_id = p.folder_id
            WHERE activity_feed.entity_type = 'product'
            AND p.id = activity_feed.entity_id
            UNION ALL
            SELECT e.path, v.status, t.task_type, p.product_type
            FROM {schema}.versions v
            JOIN {schema}.products p ON p.id = v.product_id
            JOIN {schema}.exported_attributes e ON e.folder_id = p.folder_id
            LEFT JOIN {schema}.tasks t ON t.id = v.task_id
            WHERE activity_feed.entity_type = 'version'
            AND v.id = activity_feed.entity_id
        ) AS activity_entity ON TRUE
    """


async def get_activities(
    root,
    info: Info,
    first: ARGFirst = None,
    after: ARGAfter = None,
    last: ARGLast = None,
    before: ARGBefore = None,
    entity_type: Annotated[str | None, argdesc("Entity type to filter by")] = None,
    entity_ids: Annotated[
        list[str] | None, argdesc("List of entity IDs to filter by")
    ] = None,
    entity_names: Annotated[
        list[str] | None, argdesc("List of entity names to filter by")
    ] = None,
    activity_types: Annotated[
        list[str] | None, argdesc("List of activity types to filter by")
    ] = None,
    reference_types: Annotated[
        list[str] | None, argdesc("List of reference types to filter by")
    ] = None,
    activity_ids: Annotated[
        list[str] | None, argdesc("List of activity IDs to filter by")
    ] = None,
    tags: Annotated[list[str] | None, argdesc("List of tags to filter by")] = None,
    categories: Annotated[
        list[str | None] | None, argdesc("List of categories to filter by")
    ] = None,
    changed_before: Annotated[
        str | None, argdesc("Filter activities updated before this timestamp")
    ] = None,
    changed_after: Annotated[
        str | None, argdesc("Filter activities updated after this timestamp")
    ] = None,
    authors: Annotated[
        list[str] | None, argdesc("Filter for activities based on author names")
    ] = None,
    folder_ids: Annotated[
        list[str] | None,
        argdesc("Activities on these folders and on everything under them"),
    ] = None,
    entity_statuses: Annotated[
        list[str] | None, argdesc("Activities on entities with these statuses")
    ] = None,
    task_types: Annotated[
        list[str] | None,
        argdesc("Activities on tasks of these types and on their versions"),
    ] = None,
    product_types: Annotated[
        list[str] | None,
        argdesc("Activities on products of these types and on their versions"),
    ] = None,
    filter: Annotated[
        str | None, argdesc("Filter activities using QueryFilter")
    ] = None,
    important: Annotated[
        bool | None,
        argdesc(
            "Only the important (or only the other) part of the inbox "
            "of the user who sends the query"
        ),
    ] = None,
) -> ActivitiesConnection:
    project_name = root.project_name
    project = await ProjectEntity.load(project_name)
    info.context["project"] = project

    # Ensure the guest user is allowed in this project

    user = info.context["user"]
    if user.is_guest:
        if guest_access := user.data.get("guestAccess"):
            has_project_access = any(
                ga for ga in guest_access if ga.get("projectName") == project_name
            )
            if not has_project_access:
                raise Exception("Guest user not allowed in this project")

        else:
            if user.attrib.email not in project.data.get("guestUsers", {}):
                raise Exception("Guest user not allowed in this project")

    # load activity categories and push them to context as
    # a dictionary for easy access

    activity_categories = await ActivityCategories.get_activity_categories(project_name)
    info.context["activity_categories"] = {}
    for cat in activity_categories:
        cat_name = cat["name"].strip()
        info.context["activity_categories"][cat_name] = {
            "color": cat.get("color"),
            "name": cat_name,
        }

    # SQL components

    sql_cte = []
    sql_joins = []
    sql_conditions = []

    if not (entity_type and entity_ids):
        if root.__class__.__name__ == "FolderNode":
            entity_type = "folder"
            entity_ids = [root.id]
        elif root.__class__.__name__ == "ProductNode":
            entity_type = "product"
            entity_ids = [root.id]
        elif root.__class__.__name__ == "VersionNode":
            entity_type = "version"
            entity_ids = [root.id]
        elif root.__class__.__name__ == "TaskNode":
            entity_type = "task"
            entity_ids = [root.id]
        elif root.__class__.__name__ == "WorkfileNode":
            entity_type = "workfile"
            entity_ids = [root.id]
        elif root.__class__.__name__ == "RepresentationNode":
            entity_type = "representation"
            entity_ids = [root.id]
        elif activity_ids:
            pass
        else:
            reference_types = reference_types or ["origin"]

    if activity_ids is not None:
        sql_conditions.append(f"activity_id IN {SQLTool.id_array(activity_ids)}")

    if changed_before:
        # ensure the date is a valid ISO 8601 datetime
        changed_before_dt = datetime.fromisoformat(changed_before)
        sql_conditions.append(f"updated_at < '{changed_before_dt.isoformat()}'")

    if changed_after:
        # ensure the date is a valid ISO 8601 datetime
        changed_after_dt = datetime.fromisoformat(changed_after)
        sql_conditions.append(f"updated_at > '{changed_after_dt.isoformat()}'")

    if activity_types is not None:
        validate_name_list(activity_types)

        at_conds = []
        if "checklist" in activity_types:
            # checklist is not an actual activity type, so we exclude it
            # from the IN condition and add an extra condition for it
            activity_types.remove("checklist")

            if "comment" not in activity_types:
                # we want checklists, but not generic comments
                # if "comment" is included, all comments are included,
                # including those with checklists, so no need to add extra condition

                at_conds.append(
                    "(activity_type = 'comment' AND activity_data->>'hasChecklist' IS NOT NULL)"  # noqa: E501
                )

        if activity_types:
            at_conds.append(f"activity_type IN {SQLTool.array(activity_types)}")

        if at_conds:
            sql_conditions.append(f"({' OR '.join(at_conds)})")

    if reference_types is not None:
        validate_name_list(reference_types)
        sql_conditions.append(f"reference_type IN {SQLTool.array(reference_types)}")

    if tags:
        validate_name_list(tags)
        sql_conditions.append(f"tags @> {SQLTool.array(tags, curly=True)}")

    if user.is_guest:
        # guest users can only see activities that are tagged with
        # entityList they have access to AND the category matches
        # one of the categories that are allowed to access (or NULL)

        # allowed categories are stored in powerpack addon settings
        # this is different from guestCommentCategory, that is stored per list
        # in entityList.data and is used to determine whether user CAN comment
        # and with which category

        accessible_categories = await ActivityCategories.get_accessible_categories(
            user,
            project=project,
        )

        if guest_access := user.data.get("guestAccess"):
            ids = [
                ga["id"]
                for ga in guest_access
                if ga.get("projectName") == project_name
                and ga.get("type") == "entityList"
                and ga.get("id")
            ]
            if not ids:
                # guest has no access to any lists, so cannot see any activities
                return ActivitiesConnection()

            sql_cte.append(
                f"""
                accessible_lists AS (
                    SELECT id, data FROM project_{project_name}.entity_lists
                    WHERE id IN {SQLTool.id_array(ids)}
                )
                """
            )

        else:
            sql_cte.append(
                f"""
                accessible_lists AS (
                    SELECT
                        id, data FROM project_{project_name}.entity_lists
                    WHERE
                        COALESCE((access->'guest:{user.attrib.email}')::INTEGER, 0) > 0
                )
                """
            )

        sql_joins.append(
            f"""
            JOIN accessible_lists ON
                (activity_data->>'entityList')::UUID = accessible_lists.id
            AND (
                activity_data->>'category' IS NULL
                OR activity_data->>'category' = ANY({
                SQLTool.array(accessible_categories, curly=True)
            })
            )
            """
        )
    elif not user.is_manager:
        # normal users can see activities that match their readable categories
        accessible_categories = await ActivityCategories.get_accessible_categories(
            user,
            project=project,
        )
        if accessible_categories:
            sql_conditions.append(
                f"""
                (
                    activity_data->>'category' IS NULL
                    OR activity_data->>'category' = ANY({
                    SQLTool.array(accessible_categories, curly=True)
                })
                )
                """
            )
        else:
            # user has no access to any categories,
            # so can see only activities without category
            sql_conditions.append("activity_data->>'category' IS NULL")

        try:
            access_list = await create_folder_access_list(root, info)
        except ForbiddenException:
            # no readable folder: drop rows instead of failing the whole query
            access_list = []
        if access_list == []:
            sql_conditions.append("FALSE")
        elif access_list is not None:
            origin_id = "(activity_data->'origin'->>'id')::UUID"
            sql_joins.append(
                f"""
                LEFT JOIN project_{project_name}.hierarchy AS origin_folder
                ON origin_folder.id = CASE activity_data->'origin'->>'type'
                    WHEN 'folder' THEN {origin_id}
                    WHEN 'task' THEN (
                        SELECT t.folder_id FROM project_{project_name}.tasks t
                        WHERE t.id = {origin_id}
                    )
                    WHEN 'product' THEN (
                        SELECT p.folder_id FROM project_{project_name}.products p
                        WHERE p.id = {origin_id}
                    )
                    WHEN 'version' THEN (
                        SELECT p.folder_id FROM project_{project_name}.versions v
                        JOIN project_{project_name}.products p ON p.id = v.product_id
                        WHERE v.id = {origin_id}
                    )
                    WHEN 'representation' THEN (
                        SELECT p.folder_id
                        FROM project_{project_name}.representations r
                        JOIN project_{project_name}.versions v ON v.id = r.version_id
                        JOIN project_{project_name}.products p ON p.id = v.product_id
                        WHERE r.id = {origin_id}
                    )
                    WHEN 'workfile' THEN (
                        SELECT t.folder_id FROM project_{project_name}.workfiles w
                        JOIN project_{project_name}.tasks t ON t.id = w.task_id
                        WHERE w.id = {origin_id}
                    )
                END
                """
            )
            sql_conditions.append(
                f"origin_folder.path like ANY ('{{ {','.join(access_list)} }}')"
            )

    if categories:
        cat_conds = []
        if None in categories:
            cat_conds.append("activity_data->>'category' IS NULL")
        cats = [c for c in categories if c is not None]
        if cats:
            cat_conds.append(f"activity_data->>'category' IN {SQLTool.array(cats)}")
        sql_conditions.append(f"({SQLTool.conditions(cat_conds, 'OR', False)})")

    if entity_ids is not None:
        sql_conditions.append(f"entity_id IN {SQLTool.array(entity_ids)}")
        # do not list mentions on the same entity
        # FIXME
        # sql_conditions.append(
        #     f"""
        #     (
        #         reference_type != 'origin'
        #         AND reference_id IN {SQLTool.array(entity_ids)}
        #     )
        #     """
        # )
    if entity_names is not None:
        validate_name_list(entity_names)
        sql_conditions.append(f"entity_name IN {SQLTool.array(entity_names)}")

    if authors:
        authors_array = SQLTool.array(authors, curly=True)
        sql_conditions.append(f"activity_data->>'author' = ANY({authors_array})")

    #
    # Filters by the entity the activity is on
    #

    entity_conditions = []

    if folder_ids is not None:
        if not folder_ids:
            return ActivitiesConnection()
        entity_conditions.append(
            await folder_subtree_condition(
                project_name, folder_ids, "activity_entity.folder_path"
            )
        )

    if entity_statuses is not None:
        if not entity_statuses:
            return ActivitiesConnection()
        validate_status_list(entity_statuses)
        entity_conditions.append(
            f"activity_entity.status IN {SQLTool.array(entity_statuses)}"
        )

    if task_types is not None:
        if not task_types:
            return ActivitiesConnection()
        validate_type_name_list(task_types)
        entity_conditions.append(
            f"activity_entity.task_type IN {SQLTool.array(task_types)}"
        )

    if product_types is not None:
        if not product_types:
            return ActivitiesConnection()
        validate_type_name_list(product_types)
        entity_conditions.append(
            f"activity_entity.product_type IN {SQLTool.array(product_types)}"
        )

    if entity_conditions:
        sql_joins.append(get_activity_entity_join(project_name))
        sql_conditions.extend(entity_conditions)

    if filter:
        fdata = json.loads(filter)
        fq = QueryFilter(**fdata)
        if fcond := build_filter(
            fq,
            column_whitelist=ACTIVITY_FEED_ALLOWED_KEYS,
            json_fields=["activity_data", "reference_data"],
        ):
            sql_conditions.append(fcond)

    if important is not None:
        # the same split as the inbox of the user shows
        sql_conditions.append(inbox_importance_condition(important=important))

    #
    # Pagination
    #

    order_by = ["created_at", "creation_order"]
    ordering, paging_conds, cursor = create_pagination(
        order_by,
        first,
        after,
        last,
        before,
        skippable=True,
    )
    sql_conditions.append(paging_conds)

    #
    # Build the query
    #

    if sql_cte:
        cte = ", ".join(sql_cte)
        cte = f"WITH {cte}"
    else:
        cte = ""

    query = f"""
        {cte}
        SELECT {cursor}, *
        FROM project_{project_name}.activity_feed t
        {" ".join(sql_joins)}
        {SQLTool.conditions(sql_conditions)}
        {ordering}
    """

    # Keep this here for future debugging
    # from ayon_server.logging import logger
    #
    # logger.trace(f"Querying activities: {query}")

    return await resolve(
        ActivitiesConnection,
        ActivityEdge,
        ActivityNode,
        query,
        project_name=project_name,
        first=first,
        last=last,
        context=info.context,
        order_by=order_by,
        skippable=True,
    )

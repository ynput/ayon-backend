from typing import Annotated

from ayon_server.entities import ProjectEntity
from ayon_server.exceptions import BadRequestException, NotFoundException
from ayon_server.graphql.connections import EntityListsConnection
from ayon_server.graphql.edges import EntityListEdge
from ayon_server.graphql.nodes.entity_list import EntityListNode
from ayon_server.graphql.resolvers.common import (
    ARGAfter,
    ARGBefore,
    ARGFirst,
    ARGIds,
    ARGLast,
    argdesc,
    resolve,
    sortdesc,
)
from ayon_server.graphql.resolvers.pagination import (
    OrderBy,
    create_pagination,
    get_sort_keys,
    sort_columns,
    with_tiebreakers,
)
from ayon_server.graphql.types import Info
from ayon_server.helpers.entity_access import EntityAccessHelper
from ayon_server.sqlfilter import QueryFilter, build_filter
from ayon_server.utils import SQLTool, json_loads

from .common import build_search_conditions

SORT_OPTIONS = {
    "label": "label",
    "owner": "created_by",
    "entityListType": "entity_list_type",
    "createdAt": "created_at",
    "updatedAt": "updated_at",
    "count": "(data->'count')::integer",
    "active": "active::integer",
}

FILTER_OPTIONS = [
    "label",
    "owner",
    "entity_type",
    "entity_list_type",
    "created_at",
    "updated_at",
    "count",
    "active",
    "created_by",
    "updated_by",
]


async def get_entity_lists(
    root,
    info: Info,
    first: ARGFirst = None,
    after: ARGAfter = None,
    last: ARGLast = None,
    before: ARGBefore = None,
    ids: ARGIds = None,
    filter: Annotated[str | None, argdesc("Filter tasks using QueryFilter")] = None,
    search: Annotated[str | None, argdesc("Fuzzy text search filter")] = None,
    sort_by: Annotated[list[str] | None, sortdesc(SORT_OPTIONS)] = None,
) -> EntityListsConnection:
    project_name = root.project_name
    sql_conditions = []

    project = await ProjectEntity.load(project_name)
    user = info.context["user"]
    info.context["project"] = project

    # Load explicit IDs

    if ids:
        if not ids:
            return EntityListsConnection()
        sql_conditions.append(f"id in {SQLTool.id_array(ids)}")

    if user.is_guest:
        if guest_access := user.data.get("guestAccess"):
            ids = [
                ga["id"]
                for ga in guest_access
                if ga.get("projectName") == project_name
                and ga.get("type") == "entityList"
                and ga.get("id")
            ]
            if not ids:
                return EntityListsConnection()
            sql_conditions.append(f"id in {SQLTool.id_array(ids)}")
        else:
            sql_conditions.append(f"""
                (
                access->>'guest:{user.attrib.email}' IS NOT NULL
                OR (access->'__guests__')::INTEGER > 0
                )
                """)

    if access_condition := await EntityAccessHelper.sql_condition(
        user,
        level=EntityAccessHelper.READ,
        project=project,
        default_open=True,
    ):
        sql_conditions.append(access_condition)

    #
    # Filtering
    #

    if filter:
        fdata = json_loads(filter)
        fq = QueryFilter(**fdata)
        if fcond := build_filter(fq, column_whitelist=FILTER_OPTIONS):
            sql_conditions.append(fcond)

    if search:
        if cond := build_search_conditions(search, ["label", "entity_type"]):
            sql_conditions.append(cond)

    #
    # Pagination and sorting
    #

    order_by: OrderBy = []
    for sort_key, descending in get_sort_keys(sort_by):
        columns: list[str] = []
        if sort_key in SORT_OPTIONS:
            columns.append(SORT_OPTIONS[sort_key])
        elif sort_key == "path":
            columns.extend(["hierarchy.path", "tasks.name"])
        else:
            raise BadRequestException(f"Invalid sort_by value: {sort_key}")

        order_by.extend(sort_columns(columns, descending))

    order_by = with_tiebreakers(order_by, "creation_order")

    ordering, paging_conds, cursor = create_pagination(
        order_by,
        first,
        after,
        last,
        before,
    )
    sql_conditions.append(paging_conds)

    #
    # Build the query
    #

    query = f"""
        SELECT {cursor}, *
        FROM project_{project_name}.entity_lists
        {SQLTool.conditions(sql_conditions)}
        {ordering}
    """
    #
    # from ayon_server.logging import logger
    #
    # logger.trace(f"QUERY ENTITY LISTS {query}")

    return await resolve(
        EntityListsConnection,
        EntityListEdge,
        EntityListNode,
        query,
        project_name=project_name,
        first=first,
        last=last,
        context=info.context,
        order_by=order_by,
    )


async def get_entity_list(root, info: Info, id: str) -> EntityListNode:
    """Return a folder node based on its ID"""
    if not id:
        raise BadRequestException("Entity list ID is not specified")
    connection = await get_entity_lists(root, info, ids=[id])
    if not connection.edges:
        raise NotFoundException("Entity list not found")
    return connection.edges[0].node

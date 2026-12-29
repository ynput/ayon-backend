import json
from typing import Annotated

from graphql.pyutils import camel_to_snake

from ayon_server.access.utils import AccessChecker
from ayon_server.exceptions import (
    BadRequestException,
    NotImplementedException,
)
from ayon_server.graphql.nodes.entity_list import (
    EntityListItemEdge,
    EntityListItemsConnection,
    EntityListNode,
)
from ayon_server.graphql.types import Info
from ayon_server.lib.postgres import Postgres
from ayon_server.sqlfilter import JSON_FIELDS, QueryFilter, build_filter
from ayon_server.utils import SQLTool

from .common import (
    ARGAfter,
    ARGBefore,
    ARGFirst,
    ARGLast,
    ColumnMetadata,
    FieldInfo,
    argdesc,
    build_search_conditions,
    create_folder_access_list,
    get_resolved_attrib_expression,
    latest_comments_sql,
    resolve,
)
from .featured_versions import (
    done_statuses_cte,
    featured_version_id,
    featured_version_joins,
)
from .field_stats import (
    MetricTargetInput,
    generate_field_stats,
    generate_specific_stats_columns,
    generate_stats_columns,
)
from .pagination import (
    OrderBy,
    create_pagination,
    decode_row_cursor,
    encode_cursor,
    get_sort_keys,
    sort_columns,
    with_tiebreakers,
)
from .sorting import get_attrib_sort_case

COLS_ITEMS = [
    "id",
    "entity_id",
    "entity_list_id",
    "position",
    "label",
    "attrib",
    "data",
    "tags",
    "folder_path",
    "created_at",
    "updated_at",
    "created_by",
    "updated_by",
]


COLS_COMMON = [
    "id",
    "attrib",
    "data",
    "active",
    "status",
    "tags",
    "created_at",
    "updated_at",
]


ITEM_SORT_OPTIONS = {
    "position": "position",
    "label": "label",
    "createdAt": "created_at",
    "updatedAt": "updated_at",
    "createdBy": "created_by",
    "updatedBy": "updated_by",
    "folderPath": "folder_path",
    "path": "folder_path",
}


ENTITY_SORT_OPTIONS: dict[str, dict[str, str]] = {
    "version": {
        "productName": "_entity__product_name",
    },
    "product": {
        "productName": "_entity_name",
    },
}


# Types create_pagination can't tell from the column (or compare: booleans)
ENTITY_SORT_CASTS = {
    "active": "::integer",
    "created_at": "::timestamptz",
    "updated_at": "::timestamptz",
}


# Stored columns of the entities (besides COLS_COMMON)
ENTITY_COLS: dict[str, list[str]] = {
    "folder": ["name", "label", "folder_type", "parent_id", "thumbnail_id"],
    "task": ["name", "label", "task_type", "thumbnail_id", "assignees", "folder_id"],
    "product": ["name", "folder_id", "product_type", "product_base_type"],
    "version": ["version", "product_id", "task_id", "thumbnail_id", "author"],
    "representation": ["name", "version_id", "files", "traits"],
    "workfile": ["path", "task_id", "thumbnail_id", "created_by", "updated_by"],
}


def cols_for_entity(entity_type: str) -> list[str]:
    if entity_type not in ENTITY_COLS:
        # this cannot happen, but let's be safe
        raise NotImplementedException(
            f"Entity lists with {entity_type} are not supported"
        )
    return COLS_COMMON + ENTITY_COLS[entity_type]


async def get_entity_list_items(
    root: EntityListNode,
    info: Info,
    first: ARGFirst = None,
    after: ARGAfter = None,
    last: ARGLast = None,
    before: ARGBefore = None,
    sort_by: list[str] | None = None,
    filter: str | None = None,
    search: Annotated[str | None, argdesc("Fuzzy text search filter")] = None,
    featured_only: list[str] | None = None,
    accessible_only: bool = False,
    calculate_statistics: Annotated[
        bool, argdesc("Whether to calculate column statistics")
    ] = False,
    calculate_specific_statistics: Annotated[
        list[MetricTargetInput] | None,
        argdesc("Map of attribute names to lists of desired statistical aggregations"),
    ] = None,
) -> EntityListItemsConnection:
    project_name = root.project_name
    entity_type = root.entity_type

    # Ensure we're not querying multiple entity types
    # and store the entity type in the context;
    # We need it in the edge to create the node

    if orig_et := info.context.get("entity_type"):
        if orig_et != entity_type:
            raise BadRequestException(
                "Queried multiple entity types in the same query. "
                "This is not supported (and will not be)."
            )
    else:
        info.context["entity_type"] = entity_type

    # Get attribute definition for the entity list
    # Keyed by list, as one query may resolve items of several lists
    attrs = root._data.get("attributes") or []
    info.context.setdefault("list_attributes", {})[root.id] = {
        attr["name"]: attr["data"].get("type", "string") for attr in attrs
    }

    fields = FieldInfo(info, None)

    #
    # entity_list_items columns
    #

    sql_cte = []
    sql_joins = []
    sql_columns = [f"i.{col} {col}" for col in COLS_ITEMS]
    sql_conditions = [f"entity_list_id = '{root.id}'"]

    # Entity access control
    #
    # There are two options for preventing users to access underlying entities,
    # if they don't have access to them:
    #
    #  - When `accessible_only` is set to True, we will only return items that
    #    are accessible to the user. This is done by filtering the items on the
    #    SQL level. For this method, we need folder_access_list
    #
    #  - When `accessible_only` is set to False, we will return all items,
    #    including the item metadata, but node will be set to null.
    #    This is implemented on EntityListItemEdge level and we need access_checker
    #    to do that.

    if info.context["user"].is_guest:
        # Guest users can access underlying entities as long they have
        # access to the entity list itself, so we don't need to do anything
        pass

    elif accessible_only:
        access_list = await create_folder_access_list(root, info)
        if access_list is not None:
            # if access list is None, user has access to everything within the project
            # so we don't need to filter anything

            sql_conditions.append(
                f"folder_path ILIKE ANY  ('{{ {','.join(access_list)} }}')"
            )

    elif "access_checker" not in info.context:
        # Push access checker to the context, so it is available for all item edges
        access_checker = AccessChecker()
        await access_checker.load(info.context["user"], project_name, "read")
        info.context["access_checker"] = access_checker

    #
    # Join with the actual entity
    #

    cols = cols_for_entity(entity_type)

    sql_joins.append(
        f"""
        INNER JOIN project_{project_name}.{entity_type}s e
        ON e.id = i.entity_id
        """
    )
    for col in cols:
        sql_columns.append(f"e.{col} as _entity_{col}")

    # Special cases:

    allowed_parent_keys = []

    #
    # Common CTEs
    #

    if fields.any_endswith("latestComments"):
        # Correlated subquery: only the comments of the page's items are read
        comments = latest_comments_sql(project_name, entity_type, "e.id")
        sql_columns.append(f"{comments} AS _entity_latest_comments")

    #
    # Per-entity type CTEs, joins and columns
    #

    if entity_type == "task":
        if fields.any_endswith("hasReviewables"):
            sql_cte.append(
                f"""
                reviewables AS (
                    SELECT v.task_id AS entity_id
                    FROM project_{project_name}.activity_feed af
                    INNER JOIN project_{project_name}.versions v
                    ON af.entity_id = v.id
                    AND af.entity_type = 'version'
                    AND af.activity_type = 'reviewable'
                )
                """
            )

            sql_columns.append(
                """
                EXISTS (
                SELECT 1 FROM reviewables WHERE entity_id = e.id
                ) AS _entity_has_reviewables
                """
            )

        # when querying tasks, we need the parent folder attributes
        # as well because of the inheritance
        sql_columns.append("px.attrib as _entity_inherited_attributes")
        sql_columns.append("pf.folder_type as _parent_folder_type")
        sql_columns.append("hierarchy.path AS _entity__folder_path")
        sql_joins.extend(
            [
                f"""
                INNER JOIN project_{project_name}.exported_attributes AS px
                ON e.folder_id = px.folder_id
                """,
                f"""
                INNER JOIN project_{project_name}.folders AS pf
                ON e.folder_id = pf.id
                """,
                f"""
                INNER JOIN project_{project_name}.hierarchy AS hierarchy
                ON e.folder_id = hierarchy.id
                """,
            ]
        )
        allowed_parent_keys = ["folder_type"]

    elif entity_type == "folder":
        if fields.any_endswith("hasReviewables"):
            sql_cte.append(
                f"""
                reviewables AS (
                    SELECT p.folder_id AS entity_id
                    FROM project_{project_name}.activity_feed af
                    INNER JOIN project_{project_name}.versions v
                    ON af.entity_id = v.id
                    AND af.entity_type = 'version'
                    AND  af.activity_type = 'reviewable'
                    INNER JOIN project_{project_name}.products p
                    ON p.id = v.product_id
                )
                """
            )

            sql_columns.append(
                """
                EXISTS (
                SELECT 1 FROM reviewables WHERE entity_id = e.id
                ) AS _entity_has_reviewables
                """
            )

        # when querying folders, we need the parent folder attributes
        # and also the project attribute in the case of root folders
        # ... yeah. and also the hierarchy path
        sql_columns.extend(
            [
                "px.attrib AS _entity_inherited_attributes",
                "pr.attrib AS _entity_project_attributes",
                "pf.folder_type AS _parent_folder_type",
                "hierarchy.path AS _entity_path",
            ]
        )
        sql_joins.extend(
            [
                f"""
                LEFT JOIN project_{project_name}.exported_attributes AS px
                ON e.parent_id = px.folder_id
                """,
                f"""
                LEFT JOIN project_{project_name}.folders AS pf
                ON e.parent_id = pf.id
                """,
                f"""
                INNER JOIN public.projects AS pr
                ON pr.name ILIKE '{project_name}'
                """,
                f"""
                INNER JOIN project_{project_name}.hierarchy AS hierarchy
                ON e.id = hierarchy.id
                """,
            ]
        )
        allowed_parent_keys = ["folder_type"]

    elif entity_type == "product":
        sql_columns.extend(
            [
                "pf.folder_type as _parent_folder_type",
                "hierarchy.path AS _entity__folder_path",
            ]
        )
        sql_joins.extend(
            [
                f"""
                INNER JOIN project_{project_name}.folders AS pf
                ON e.folder_id = pf.id
                """,
                f"""
                INNER JOIN project_{project_name}.hierarchy AS hierarchy
                ON e.folder_id = hierarchy.id
                """,
            ]
        )
        allowed_parent_keys = ["folder_type"]

    elif entity_type == "version":
        sql_columns.extend(
            [
                "pf.folder_type as _parent_folder_type",
                "pd.product_type as _parent_product_type",
                "pt.task_type as _parent_task_type",
                "hierarchy.path AS _entity__folder_path",
                "pd.name AS _entity__product_name",
            ]
        )
        sql_joins.extend(
            [
                f"""
                INNER JOIN project_{project_name}.products AS pd
                ON e.product_id = pd.id
                """,
                f"""
                INNER JOIN project_{project_name}.folders AS pf
                ON pd.folder_id = pf.id
                """,
                f"""
                LEFT JOIN project_{project_name}.tasks AS pt
                ON e.task_id = pt.id
                """,
                f"""
                INNER JOIN project_{project_name}.hierarchy AS hierarchy
                ON pd.folder_id = hierarchy.id
                """,
            ]
        )
        allowed_parent_keys = ["folder_type", "product_type", "task_type"]

        # For versions, we also need hasReviewables
        if fields.any_endswith("hasReviewables"):
            sql_cte.append(
                f"""
                reviewables AS (
                    SELECT entity_id FROM project_{project_name}.activity_feed
                    WHERE entity_type = 'version'
                    AND   activity_type = 'reviewable'
                )
                """
            )

            sql_columns.append(
                """
                EXISTS (
                SELECT 1 FROM reviewables WHERE entity_id = e.id
                ) AS _entity_has_reviewables
                """
            )

    # Unified attributes
    # Create additions column _all_attrib that contains all attributes
    # from the entity and the item itself - used for sorting and filtering.
    # _listed_entity_attrib has the entity's attributes without the item's
    # values (not prefixed with _entity_, so it's not passed to the node)

    inherited = "px.attrib" if entity_type in ("folder", "task") else None
    project = "pr.attrib" if entity_type == "folder" else None
    entity_attrib = get_resolved_attrib_expression(
        entity_type, "e.attrib", inherited=inherited, project=project
    )
    item_attrib = get_resolved_attrib_expression(
        entity_type,
        "e.attrib",
        inherited=inherited,
        project=project,
        overrides="i.attrib",
        list_attributes=info.context["list_attributes"][root.id],
    )
    sql_columns.append(f"{item_attrib} as _all_attrib")
    sql_columns.append(f"{entity_attrib} as _listed_entity_attrib")

    #
    # Sorting
    #

    sort_keys = get_sort_keys(sort_by)

    # Attributes of the folder the item is in (folderAttrib.* sort keys),
    # joined only when they are used
    folder_attrib_column: str | None = None
    if any(key.name.startswith("folderAttrib.") for key in sort_keys):
        if entity_type == "folder":
            folder_attrib_column = "_listed_entity_attrib"
        elif entity_type == "task":
            sql_columns.append("px.attrib AS _folder_attrib")
            folder_attrib_column = "_folder_attrib"
        elif entity_type in ("product", "version"):
            folder_id = "e.folder_id" if entity_type == "product" else "pd.folder_id"
            sql_joins.append(
                f"""
                INNER JOIN project_{project_name}.exported_attributes AS fx
                ON fx.folder_id = {folder_id}
                """
            )
            sql_columns.append("fx.attrib AS _folder_attrib")
            folder_attrib_column = "_folder_attrib"

    order_by: OrderBy = []

    for sort_key, descending in sort_keys:
        columns: list[str] = []
        if item_sort_by := ITEM_SORT_OPTIONS.get(sort_key):
            columns.append(item_sort_by)

        elif sort_key in ITEM_SORT_OPTIONS.values():
            columns.append(sort_key)

        elif entity_sort_by := ENTITY_SORT_OPTIONS.get(entity_type, {}).get(sort_key):
            columns.append(entity_sort_by)

        elif sort_key.startswith("attrib."):
            attr_name = sort_key[7:]
            attr_case = await get_attrib_sort_case(attr_name, "_all_attrib")
            columns.append(attr_case)

        elif sort_key.startswith("entityAttrib."):
            attr_name = sort_key.removeprefix("entityAttrib.")
            attr_case = await get_attrib_sort_case(attr_name, "_listed_entity_attrib")
            columns.append(attr_case)

        elif sort_key.startswith("folderAttrib."):
            if folder_attrib_column is None:
                raise BadRequestException(
                    f"Lists of {entity_type}s can't be sorted by folder attributes"
                )
            attr_name = sort_key.removeprefix("folderAttrib.")
            attr_case = await get_attrib_sort_case(attr_name, folder_attrib_column)
            columns.append(attr_case)

        elif sort_key.startswith("entity"):
            s = camel_to_snake(sort_key)
            s = s.removeprefix("entity_")
            if s not in cols:
                raise BadRequestException(
                    f"Invalid entity sort key {sort_key}. "
                    f"Available are: {', '.join(cols)}"
                )
            columns.append(f"_entity_{s}{ENTITY_SORT_CASTS.get(s, '')}")

        elif sort_key.startswith("parent"):
            s = camel_to_snake(sort_key)
            s = s.removeprefix("parent_")
            if s not in allowed_parent_keys:
                raise BadRequestException(
                    f"Invalid parent sort key {s}. "
                    f"Available are: {', '.join(allowed_parent_keys)}"
                )
            columns.append(f"_parent_{s}")

        else:
            # This is not a valid sort key
            raise BadRequestException(f"Invalid sort key {sort_key}")

        order_by.extend(sort_columns(columns, descending))

    # secondary sorting for duplicate values
    # unless we're already sorting by position

    order_by = with_tiebreakers(order_by, "position")

    ordering = ""
    cursor = "''"
    if not calculate_statistics and not calculate_specific_statistics:
        # Items the user can't access have cursors referring to the item
        # (EntityListItemEdge): page from the item's sort values
        if item_id := decode_row_cursor(before or after):
            _, _, cursor_columns = create_pagination(order_by)
            row = await Postgres.fetchrow(
                f"""
                {"WITH " + ", ".join(sql_cte) if sql_cte else ""}
                SELECT {cursor_columns} FROM (
                    SELECT {", ".join(sql_columns)}
                    FROM project_{project_name}.entity_list_items i
                    {"".join(sql_joins)}
                ) as sub
                WHERE entity_list_id = $1 AND id = $2
                """,
                root.id,
                item_id,
            )
            if row is None:
                raise BadRequestException("Invalid cursor")
            item_cursor = encode_cursor(
                [row[f"cursor_{i}"] for i in range(len(order_by))]
            )
            if before:
                before = item_cursor
            else:
                after = item_cursor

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
    # Featured versions (hero / latest done / latest)
    #

    if featured_only is not None:
        if entity_type != "version":
            raise BadRequestException("featuredOnly is supported for version lists")
        if not featured_only:
            return EntityListItemsConnection(edges=[])
        aliases, featured_id = featured_version_id(featured_only)
        featured_joins = featured_version_joins(project_name, "e")
        sql_cte.append(done_statuses_cte(project_name))
        sql_joins.extend(featured_joins[alias] for alias in dict.fromkeys(aliases))
        sql_columns.append(f"{featured_id} AS _featured_version_id")
        sql_conditions.append("entity_id = _featured_version_id")

    #
    # Filtering
    #

    if filter:
        column_whitelist = [
            *COLS_ITEMS,
            *[f"entity_{col}" for col in cols],
            *[f"parent_{col}" for col in allowed_parent_keys],
        ]

        fdata = json.loads(filter)
        fq = QueryFilter(**fdata)
        try:
            filter = build_filter(
                fq,
                column_whitelist=column_whitelist,
                json_fields=[*JSON_FIELDS, "entity_attrib"],
                column_map={
                    "attrib": "_all_attrib",
                    **{f"entity_{col}": f"_entity_{col}" for col in cols},
                    # after the entity columns, which also have entity_attrib
                    "entity_attrib": "_listed_entity_attrib",
                    **{
                        f"parent_{col}": f"_parent_{col}" for col in allowed_parent_keys
                    },  # noqa: E501
                },
            )
        except ValueError as e:
            raise BadRequestException(str(e))
        if filter is not None:
            sql_conditions.append(filter)

    #
    # Search
    #
    if search:
        if entity_type == "folder":
            hierarchy_path_col = "_entity_path"
        elif entity_type in ("task", "product", "version"):
            hierarchy_path_col = "_entity__folder_path"
        else:
            hierarchy_path_col = None

        if entity_type == "version":
            sql_columns.append("pd.name AS _search_entity_name")
        elif entity_type == "workfile":
            sql_columns.append("e.path AS _search_entity_name")
        else:
            sql_columns.append("e.name AS _search_entity_name")

        search_columns = ["label", "_search_entity_name"]
        if hierarchy_path_col is not None:
            search_columns.append(hierarchy_path_col)

        if cond := build_search_conditions(search, search_columns):
            sql_conditions.append(cond)

    #
    # Construct the query

    if sql_cte:
        cte = ", ".join(sql_cte)
        cte = f"WITH {cte}"
    else:
        cte = ""

    columns_metadata: list[ColumnMetadata] = []

    stats_select_clause = None
    if calculate_specific_statistics:
        stats_select_clause = generate_specific_stats_columns(
            calculate_specific_statistics
        )
    elif calculate_statistics:
        stats_select_clause = generate_stats_columns(columns_metadata)

    raw_data_start = ""
    raw_data_end = ""
    if stats_select_clause:
        cte_prefix = ",\n" if cte else "WITH"
        raw_data_start = f"{cte_prefix} raw_data AS ("
        raw_data_end = f"""
        )
        SELECT
            {stats_select_clause}
        FROM raw_data;
        """

    query = f"""
        {cte}
        {raw_data_start}
        SELECT {cursor}, * FROM (
            SELECT
            {", ".join(sql_columns)}

            FROM project_{project_name}.entity_list_items i
            {"".join(sql_joins)}
        ) as sub
        {SQLTool.conditions(sql_conditions)}
        {ordering}
        {raw_data_end}
    """

    # from ayon_server.logging import logger
    #
    # logger.debug(f"Entity list items query: {query}")

    if calculate_statistics or calculate_specific_statistics:
        # List items have no default stats columns, so calculateStatistics
        # alone leaves nothing to compute (and the query has no cursor).
        field_stats = await generate_field_stats(query) if stats_select_clause else []

        return EntityListItemsConnection(edges=[], field_stats=field_stats)

    return await resolve(
        EntityListItemsConnection,
        EntityListItemEdge,
        None,
        query,
        project_name=project_name,
        first=first,
        last=last,
        context=info.context,
        order_by=order_by,
        skippable=True,
    )

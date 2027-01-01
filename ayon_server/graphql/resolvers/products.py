import json
from typing import Annotated

from ayon_server.entities import ProjectEntity
from ayon_server.exceptions import BadRequestException, NotFoundException
from ayon_server.graphql.connections import ProductsConnection
from ayon_server.graphql.edges import ProductEdge
from ayon_server.graphql.nodes.product import ProductNode
from ayon_server.graphql.resolvers.common import (
    ARGAfter,
    ARGBefore,
    ARGFirst,
    ARGHasLinks,
    ARGIds,
    ARGIncludeInternalFolder,
    ARGLast,
    ColumnMetadata,
    FieldInfo,
    argdesc,
    create_folder_access_list,
    folder_subtree_condition,
    get_folder_fields_block,
    get_has_links_conds,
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
from ayon_server.helpers.hierarchy_cache import AYON_INTERNAL_FOLDER_NAME
from ayon_server.sqlfilter import QueryFilter, build_filter
from ayon_server.types import (
    validate_name_list,
    validate_status_list,
    validate_type_name_list,
)
from ayon_server.utils import SQLTool

from .common import (
    ARGTextSearch,
    ARGTextSearchScope,
    ARGVisibility,
    EntityVisibility,
    build_search_conditions,
    build_text_search,
    latest_comments_sql,
)
from .field_stats import (
    MetricTargetInput,
    generate_field_stats,
    generate_specific_stats_columns,
    generate_stats_columns,
)
from .sorting import (
    get_attrib_sort_case,
    get_folder_types_sort_case,
    get_status_sort_case,
)

SORT_OPTIONS = {
    "name": "products.name",
    "productType": "products.product_type",
    "productBaseType": "products.product_base_type",
    "folderName": "folders.name",
    "folderType": "folders.folder_type",
    "status": "products.status",
    "createdAt": "products.created_at",
    "updatedAt": "products.updated_at",
    "latestVersionCreatedAt": (
        "COALESCE(latest_version.created_at, products.created_at)"
    ),
    "latestVersionUpdatedAt": (
        "COALESCE(latest_version.updated_at, products.updated_at)"
    ),
    "createdBy": "products.created_by",
    "updatedBy": "products.updated_by",
    "tags": "array_to_string(products.tags, '')",
    "path": "",  # for docs only
    "version": "",  # for docs only
}


async def get_products(
    root,
    info: Info,
    first: ARGFirst = None,
    after: ARGAfter = None,
    last: ARGLast = None,
    before: ARGBefore = None,
    ids: ARGIds = None,
    has_links: ARGHasLinks = None,
    folder_ids: Annotated[
        list[str] | None,
        argdesc("List of parent folder IDs to filter by"),
    ] = None,
    include_folder_children: Annotated[
        bool,
        argdesc("Include versions in child folders when folderIds is used"),
    ] = False,
    names: Annotated[
        list[str] | None,
        argdesc("Filter by a list of names"),
    ] = None,
    names_ci: Annotated[
        list[str] | None,
        argdesc("Filter by a list of names (case insensitive)"),
    ] = None,
    name_ex: Annotated[
        str | None,
        argdesc("Match product names by a regular expression"),
    ] = None,
    path_ex: Annotated[
        str | None,
        argdesc("Match product by a regex of the parent folder path regex"),
    ] = None,
    product_types: Annotated[
        list[str] | None,
        argdesc("List of product types to filter by"),
    ] = None,
    product_base_types: Annotated[
        list[str] | None, argdesc("List of base types")
    ] = None,
    statuses: Annotated[
        list[str] | None,
        argdesc("List of statuses to filter by"),
    ] = None,
    tags: Annotated[
        list[str] | None,
        argdesc("List of tags to filter by"),
    ] = None,
    search: Annotated[
        str | None,
        argdesc("Fuzzy text search filter"),
    ] = None,
    text_search: ARGTextSearch = None,
    text_search_scope: ARGTextSearchScope = None,
    filter: Annotated[
        str | None,
        argdesc("Filter products using QueryFilter"),
    ] = None,
    folder_filter: Annotated[
        str | None,
        argdesc("Filter products by their parent folders using QueryFilter"),
    ] = None,
    version_filter: Annotated[
        str | None,
        argdesc("Filter products by their versions using QueryFilter"),
    ] = None,
    task_filter: Annotated[
        str | None,
        argdesc("Filter products by their tasks (via versions) using QueryFilter"),
    ] = None,
    representation_filter: Annotated[
        str | None,
        argdesc(
            "Filter products by their representations (via versions) using QueryFilter"
        ),
    ] = None,
    has_reviewables: Annotated[
        bool | None,
        argdesc("Filter products that have at least one version with reviewables"),
    ] = None,
    sort_by: Annotated[
        list[str] | None,
        sortdesc(SORT_OPTIONS),
    ] = None,
    calculate_statistics: Annotated[
        bool, argdesc("Whether to calculate column statistics")
    ] = False,
    calculate_specific_statistics: Annotated[
        list[MetricTargetInput] | None,
        argdesc("Map of attribute names to lists of desired statistical aggregations"),
    ] = None,
    include_internal_folder: ARGIncludeInternalFolder = False,
    visibility: ARGVisibility = EntityVisibility.ALL,
) -> ProductsConnection:
    """Return a list of products."""

    project_name = root.project_name
    project = await ProjectEntity.load(project_name)
    user = info.context["user"]
    fields = FieldInfo(info, ["products.edges.node", "product"])

    if user.is_guest:
        if not ids:
            return ProductsConnection(edges=[])

    use_folder_query = False

    sql_columns = [
        "products.*",
        "hierarchy.path AS _folder_path",
        "folder_ex.attrib as inherited_attributes",
    ]

    sql_joins = [
        f"""
        INNER JOIN project_{project_name}.hierarchy AS hierarchy
        ON products.folder_id = hierarchy.id
        """,
        f"""
        INNER JOIN project_{project_name}.exported_attributes AS folder_ex
        ON products.folder_id = folder_ex.folder_id
        """,
    ]

    # joins that only add columns / only filter: see the page CTE below
    sql_output_joins = []
    sql_filter_joins = []

    sql_cte = []
    sql_conditions = []

    if ids is not None:
        if not ids:
            return ProductsConnection()
        sql_conditions.append(f"products.id IN {SQLTool.id_array(ids)}")
    else:
        if not include_internal_folder:
            sql_conditions.append(
                f"NOT starts_with(folder_ex.path, '{AYON_INTERNAL_FOLDER_NAME}')"
            )

        if visibility == EntityVisibility.VISIBLE:
            sql_conditions.append("products.active AND folder_ex.active")
        elif visibility == EntityVisibility.HIDDEN:
            sql_conditions.append("(NOT products.active OR NOT folder_ex.active)")

    if folder_ids is not None:
        if not folder_ids:
            return ProductsConnection()
        if include_folder_children:
            sql_conditions.append(
                await folder_subtree_condition(
                    project_name, folder_ids, "folder_ex.path"
                )
            )
        else:
            sql_conditions.append(
                f"products.folder_id IN {SQLTool.id_array(folder_ids)}"
            )

    elif root.__class__.__name__ == "FolderNode":
        # cannot use isinstance here because of circular imports
        sql_conditions.append(f"products.folder_id = '{root.id}'")

    if names is not None:
        if not names:
            return ProductsConnection()
        validate_name_list(names)
        sql_conditions.append(f"products.name IN {SQLTool.array(names)}")

    if names_ci is not None:
        if not names_ci:
            return ProductsConnection()
        validate_name_list(names_ci)
        names_ci = [name.lower() for name in names_ci]
        sql_conditions.append(f"LOWER(products.name) IN {SQLTool.array(names_ci)}")

    if product_types is not None:
        if not product_types:
            return ProductsConnection()
        validate_type_name_list(product_types)
        sql_conditions.append(
            f"products.product_type IN {SQLTool.array(product_types)}"
        )

    if product_base_types is not None:
        if not product_base_types:
            return ProductsConnection()
        validate_name_list(product_base_types)
        sql_conditions.append(
            f"products.product_base_type IN {SQLTool.array(product_base_types)}"
        )

    if statuses is not None:
        if not statuses:
            return ProductsConnection()
        validate_status_list(statuses)
        sql_conditions.append(f"products.status IN {SQLTool.array(statuses)}")
    if tags is not None:
        if not tags:
            return ProductsConnection()
        validate_name_list(tags)
        sql_conditions.append(f"products.tags @> {SQLTool.array(tags, curly=True)}")

    if has_links is not None:
        sql_conditions.extend(
            get_has_links_conds(project_name, "products.id", has_links)
        )

    if has_reviewables is not None:
        reviewables_cond = f"""
            EXISTS (
                SELECT 1 FROM project_{project_name}.versions AS v
                JOIN project_{project_name}.activity_feed AS af
                ON af.entity_id = v.id
                AND af.entity_type = 'version'
                AND af.activity_type = 'reviewable'
                WHERE v.product_id = products.id
            )
        """
        if has_reviewables:
            sql_conditions.append(reviewables_cond)
        else:
            sql_conditions.append(f"NOT {reviewables_cond}")

    if name_ex is not None:
        name_ex = name_ex.replace("'", "''")
        sql_conditions.append(f"products.name ~ '{name_ex}'")

    if path_ex is not None:
        path_ex = path_ex.replace("'", "''")
        sql_conditions.append(f"'/' || folder_ex.path ~ '{path_ex}'")

    #
    # Access control
    #

    user = info.context["user"]
    if not user.is_manager:
        access_list = await create_folder_access_list(root, info)
        if access_list is not None:
            sql_conditions.append(
                f"folder_ex.path like ANY ('{{ {','.join(access_list)} }}')"
            )

    if ff_field := fields.find_field("featuredVersion"):
        req_order = ff_field.arguments.get("order") or [
            "hero",
            "latestDone",
            "latest",
        ]

        # Featured versions are correlated subqueries in the select list on
        # purpose: they run only for the products that survive LIMIT, instead
        # of ranking every version in the project.
        # OFFSET 0 stops the planner from turning EXISTS into a hashed subplan
        # that reads every reviewable in the project.
        has_reviewables_col = f"""
            EXISTS (
                SELECT 1 FROM project_{project_name}.activity_feed af
                WHERE af.entity_id = v.id
                AND af.entity_type = 'version'
                AND af.activity_type = 'reviewable'
                OFFSET 0
            ) AS has_reviewables
        """
        version_cols = has_reviewables_col

        if fields.any_endswith("latestComments"):
            # Cast to text: to_jsonb would nest it as an array, and the
            # version node expects the JSON string other resolvers return
            comments = latest_comments_sql(project_name, "version", "v.id")
            version_cols += f",\n{comments}::text AS latest_comments"

        if "hero" in req_order:
            sql_columns.append(
                f"""
                (
                    SELECT to_jsonb(x.*) FROM (
                        SELECT
                            v.*,
                            hv.id AS hero_version_id,
                            {version_cols}
                        FROM project_{project_name}.versions AS hv
                        JOIN project_{project_name}.versions AS v
                        ON v.product_id = hv.product_id
                        AND v.version = ABS(hv.version)
                        WHERE hv.product_id = products.id
                        AND hv.version < 0
                        ORDER BY v.creation_order DESC
                        LIMIT 1
                    ) x
                ) AS _hero_version_data
                """
            )

        if "latestDone" in req_order:
            sql_columns.append(
                f"""
                (
                    SELECT to_jsonb(x.*) FROM (
                        SELECT v.*, {version_cols}
                        FROM project_{project_name}.versions AS v
                        WHERE v.product_id = products.id
                        AND v.version >= 0
                        AND v.status IN (
                            SELECT name FROM project_{project_name}.statuses
                            WHERE data->>'state' = 'done'
                        )
                        ORDER BY v.version DESC
                        LIMIT 1
                    ) x
                ) AS _latest_done_version_data
                """
            )

        if "latest" in req_order:
            sql_columns.append(
                f"""
                (
                    SELECT to_jsonb(x.*) FROM (
                        SELECT v.*, {version_cols}
                        FROM project_{project_name}.versions AS v
                        WHERE v.product_id = products.id
                        AND v.version >= 0
                        ORDER BY v.version DESC
                        LIMIT 1
                    ) x
                ) AS _latest_version_data
                """
            )

    #
    # Version_list
    # (this is probably not needed anymore. Should we remove it?)
    #

    if "versionList" in fields:
        sql_columns.extend(
            ["version_list.ids as version_ids", "version_list.versions as version_list"]
        )
        sql_output_joins.append(
            f"""
            LEFT JOIN LATERAL (
                SELECT
                    array_agg(v.id ORDER BY v.version) AS ids,
                    array_agg(v.version ORDER BY v.version) AS versions
                FROM project_{project_name}.versions AS v
                WHERE v.product_id = products.id
            ) AS version_list ON TRUE
            """
        )

    #
    # Fuzzy search
    #

    if search:
        if cond := build_search_conditions(
            search,
            ["products.name", "products.product_type", "folder_ex.path"],
        ):
            sql_conditions.append(cond)

    if text_search:
        cte, condition = await build_text_search(
            info.context["user"],
            project_name,
            "product",
            text_search,
            text_search_scope,
        )
        sql_cte.append(cte)
        sql_conditions.append(condition)

    #
    # Filter (actual product filter)
    #

    if filter:
        column_whitelist = [
            "id",
            "name",
            "folder_id",
            "product_type",
            "product_base_type",
            "status",
            "attrib",
            "data",
            "tags",
            "active",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
        ]
        fdata = json.loads(filter)
        fq = QueryFilter(**fdata)
        if fcond := build_filter(
            fq,
            column_whitelist=column_whitelist,
            table_prefix="products",
        ):
            sql_conditions.append(fcond)

    if folder_filter:
        column_whitelist = [
            "id",
            "name",
            "label",
            "folder_type",
            "parent_id",
            "thumbnail_id",
            "attrib",
            "data",
            "active",
            "status",
            "tags",
            "created_at",
            "updated_at",
        ]
        fdata = json.loads(folder_filter)
        fq = QueryFilter(**fdata)
        if fcond := build_filter(
            fq,
            column_whitelist=column_whitelist,
            table_prefix="folders",
            column_map={"attrib": "folder_ex.attrib"},
        ):
            sql_conditions.append(fcond)
            use_folder_query = True

    #
    # Filtering products by versions, tasks and representations
    #

    if version_filter or task_filter or representation_filter:
        version_cond = ""
        task_cond = ""
        representation_cond = ""

        if version_filter:
            column_whitelist = [
                "id",
                "version",
                "product_id",
                "task_id",
                "author",
                "status",
                "attrib",
                "data",
                "tags",
                "active",
                "created_at",
                "updated_at",
                # virtual
                "product_type",
                "product_base_type",
            ]

            fdata = json.loads(version_filter)
            fq = QueryFilter(**fdata)
            fcond = build_filter(
                fq,
                column_whitelist=column_whitelist,
                table_prefix="versions",
                column_map={
                    "product_type": "products.product_type",
                    "product_base_type": "products.product_base_type",
                },
            )
            if fcond:
                version_cond = f"{fcond}"

        if task_filter:
            column_whitelist = [
                "id",
                "name",
                "label",
                "task_type",
                "assignees",
                "status",
                "attrib",
                "data",
                "tags",
                "active",
                "created_at",
                "updated_at",
                "created_by",
                "updated_by",
            ]

            fdata = json.loads(task_filter)
            fq = QueryFilter(**fdata)
            fcond = build_filter(
                fq,
                column_whitelist=column_whitelist,
                table_prefix="tasks",
            )
            if fcond:
                task_cond = f"{fcond}"

        if representation_filter:
            column_whitelist = [
                "id",
                "name",
                "version_id",
                "files",
                "attrib",
                "data",
                "traits",
                "status",
                "tags",
                "active",
                "created_at",
                "updated_at",
            ]

            fdata = json.loads(representation_filter)
            fq = QueryFilter(**fdata)
            fcond = build_filter(
                fq,
                column_whitelist=column_whitelist,
                table_prefix="representations",
            )
            if fcond:
                # The representation has to belong to the same version that
                # matches the version and task filters, as in the versions
                # resolver.
                representation_cond = f"""
                EXISTS (
                    SELECT 1
                    FROM project_{project_name}.representations AS representations
                    WHERE representations.version_id = versions.id
                    AND {fcond}
                )
                """

        if version_cond or task_cond or representation_cond:
            vtconds = []
            tjoin = ""
            if version_cond:
                vtconds.append(version_cond)
            if task_cond:
                vtconds.append(task_cond)
                tjoin = f"""
                LEFT JOIN project_{project_name}.tasks
                ON versions.task_id = tasks.id
                """
            if representation_cond:
                vtconds.append(representation_cond)

            vtcondstr = "WHERE " + " AND ".join(vtconds)

            sql_cte.append(
                f"""
                filtered_versions AS (
                    SELECT DISTINCT product_id
                    FROM project_{project_name}.versions
                    JOIN project_{project_name}.products
                    ON versions.product_id = products.id
                    {tjoin}
                    {vtcondstr}

                )
                """
            )

            sql_filter_joins.append(
                """
                INNER JOIN filtered_versions
                ON products.id = filtered_versions.product_id
                """
            )

    sort_keys = get_sort_keys(sort_by)
    if (
        use_folder_query
        or "folder" in fields
        or not {key.name for key in sort_keys}.isdisjoint(["folderName", "folderType"])
    ):
        folder_columns, folder_joins = get_folder_fields_block(
            project_name, "products.folder_id", sql_joins=sql_joins
        )
        sql_columns.extend(folder_columns)
        sql_joins.extend(folder_joins)

    if not {key.name for key in sort_keys}.isdisjoint(
        ["latestVersionCreatedAt", "latestVersionUpdatedAt"]
    ):
        # Unlike the product itself, its latest version changes when
        # versions are published. A lateral lookup per product uses the
        # (product_id, version) index and only reads the matching products.
        sql_joins.append(
            f"""
            LEFT JOIN LATERAL (
                SELECT v.created_at, v.updated_at
                FROM project_{project_name}.versions AS v
                WHERE v.product_id = products.id
                AND v.version >= 0
                ORDER BY v.version DESC
                LIMIT 1
            ) AS latest_version ON TRUE
            """
        )

    #
    # Pagination
    #

    order_by: OrderBy = []
    for sort_key, descending in sort_keys:
        columns: list[str] = []
        if sort_key == "status":
            status_type_case = get_status_sort_case(project, "products.status")
            columns.append(status_type_case)

        elif sort_key == "folderType":
            columns.append(get_folder_types_sort_case(project))

        elif sort_key == "path":
            columns.extend(["folder_ex.path", "products.name"])

        elif sort_key == "version":
            # count by product version count
            sql_cte.append(
                f"""
                product_version_counts AS (
                    SELECT
                        product_id,
                        COUNT(*) AS version_count
                    FROM project_{project_name}.versions
                    WHERE version >= 0
                    GROUP BY product_id
                )
                """
            )
            sql_joins.append(
                """
                LEFT JOIN product_version_counts AS pvc
                ON pvc.product_id = products.id
                """
            )
            columns.append("COALESCE(pvc.version_count, 0)")

        elif sort_key.startswith("attrib."):
            attr_name = sort_key[7:]
            attr_case = await get_attrib_sort_case(attr_name, "products.attrib")
            columns.append(attr_case)

        elif sort_key.startswith("folderAttrib."):
            attr_name = sort_key.removeprefix("folderAttrib.")
            attr_case = await get_attrib_sort_case(attr_name, "folder_ex.attrib")
            columns.append(attr_case)

        elif sort_key in SORT_OPTIONS:
            columns.append(SORT_OPTIONS[sort_key])

        elif sort_key.startswith("task"):
            pass  # this is not supported - not easily solvable

        else:
            raise ValueError(f"Invalid sort_by value: {sort_key}")

        order_by.extend(sort_columns(columns, descending))

    order_by = with_tiebreakers(order_by, "products.creation_order")

    sql_from = f"project_{project_name}.products AS products"
    main_joins = sql_joins + sql_filter_joins + sql_output_joins

    ordering = ""
    cursor = "''"
    if not calculate_statistics and not calculate_specific_statistics:
        ordering, paging_conds, cursor = create_pagination(
            order_by,
            first,
            after,
            last,
            before,
        )
        sql_conditions.append(paging_conds)

        # Pick the page first and hydrate only its rows (as the versions
        # resolver does). Sorting the full rows - whole folders and their
        # attributes included - of every matching product does not fit
        # in work_mem and spills to disk.
        sql_cte.append(
            f"""
            page AS MATERIALIZED (
                SELECT products.id
                FROM project_{project_name}.products AS products
                {" ".join(sql_joins + sql_filter_joins)}
                {SQLTool.conditions(sql_conditions)}
                {ordering}
            )
            """
        )
        sql_from = f"""
            page
            INNER JOIN project_{project_name}.products AS products
            ON products.id = page.id
            """
        main_joins = sql_joins + sql_output_joins
        sql_conditions = []

    #
    # Query
    #

    if sql_cte:
        cte = ", ".join(sql_cte)
        cte = f"WITH {cte}"
    else:
        cte = ""

    sql_columns.insert(0, cursor)
    sql_columns_str = ",\n".join(sql_columns)

    default_columns_metadata: list[ColumnMetadata] = [
        ColumnMetadata("name", "string"),
        ColumnMetadata("product_type", "string"),
        ColumnMetadata("product_base_type", "string"),
        ColumnMetadata("active", "bool"),
        ColumnMetadata("status", "string"),
    ]

    stats_select_clause = None
    if calculate_specific_statistics:
        stats_select_clause = generate_specific_stats_columns(
            calculate_specific_statistics
        )
    elif calculate_statistics:
        stats_select_clause = generate_stats_columns(default_columns_metadata)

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
        SELECT {sql_columns_str}
        FROM {sql_from}
        {" ".join(main_joins)}
        {SQLTool.conditions(sql_conditions)}
        {ordering}
        {raw_data_end}
    """

    # print()
    # print("Products query:")
    # print(query)
    # print()
    #

    if stats_select_clause:
        field_stats = await generate_field_stats(query)

        return ProductsConnection(edges=[], field_stats=field_stats)

    return await resolve(
        ProductsConnection,
        ProductEdge,
        ProductNode,
        query,
        project_name=project_name,
        first=first,
        last=last,
        order_by=order_by,
        context=info.context,
    )


async def get_product(root, info: Info, id: str) -> ProductNode:
    """Return a representation node based on its ID"""
    if not id:
        raise BadRequestException("Product ID is not specified")
    connection = await get_products(root, info, ids=[id])
    if not connection.edges:
        raise NotFoundException("Product not found")
    return connection.edges[0].node

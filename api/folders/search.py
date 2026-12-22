from typing import Annotated, Literal

from ayon_server.access.utils import folder_access_list
from ayon_server.api.dependencies import CurrentUser, ProjectName
from ayon_server.graphql.resolvers.common import (
    TEXT_SEARCH_SCOPES,
    build_search_conditions,
    build_text_search,
    get_resolved_attrib_expression,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.sqlfilter import QueryFilter, build_filter
from ayon_server.types import Field, OPModel
from ayon_server.utils import SQLTool

from .router import router


class FolderSearchRequest(OPModel):
    task_filter: Annotated[
        QueryFilter | None,
        Field(title="Filter", description="Filter object used to resolve the tasks"),
    ] = None

    task_search: Annotated[
        str | None,
        Field(
            title="Text search",
            description="'fulltext' search used to resolve the tasks"
            " (deprecated: use textSearch with textSearchScope ['task'])",
            deprecated=True,
        ),
    ] = None

    folder_filter: Annotated[
        QueryFilter | None,
        Field(
            title="Folder Filter",
            description="Filter object used to resolve the folders",
        ),
    ] = None

    folder_search: Annotated[
        str | None,
        Field(
            title="Folder Text search",
            description="'fulltext' search used to resolve the folders"
            " (deprecated: use textSearch)",
            deprecated=True,
        ),
    ] = None

    search: Annotated[
        str | None,
        Field(
            title="Global Text search",
            description="Unified 'fulltext' search applied to both tasks and folders"
            " (deprecated: use textSearch with textSearchScope ['folder', 'task'])",
            deprecated=True,
        ),
    ] = None

    text_search: Annotated[
        str | None,
        Field(
            title="Text search",
            description="Folders with a match of `textSearchScope` for all words"
            " (paths, names, labels and attributes anywhere; descriptions and"
            " comments from the beginning of a word). Comma separates alternatives.",
        ),
    ] = None

    text_search_scope: Annotated[
        list[Literal["folder", "task", "product", "version", "comment"]] | None,
        Field(
            title="Text search scope",
            description="Entity types searched by `textSearch` (folder by default)",
            example=TEXT_SEARCH_SCOPES["folder"],
        ),
    ] = None


class FolderSearchResponse(OPModel):
    folder_ids: Annotated[
        list[str],
        Field(
            default_factory=list,
            description="List of folder ids containing tasks matching the query",
            example=[
                "11111111-1111-1111-1111-111111111111",
                "22222222-2222-2222-2222-222222222222",
            ],
        ),
    ]


TASK_ALLOWED_KEYS = [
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


FOLDER_ALLOWED_FIELDS = [
    "id",
    "name",
    "label",
    "folder_type",
    "parent_id",
    "attrib",
    "data",
    "active",
    "status",
    "tags",
    "created_at",
    "updated_at",
    "created_by",
    "updated_by",
]


@router.post("/search")
async def search_folders(
    user: CurrentUser,
    project_name: ProjectName,
    payload: FolderSearchRequest,
) -> FolderSearchResponse:
    sql_cte = []
    sql_joins = []
    sql_conditions = []

    if payload.search:
        # global search applied to both task and folders
        # we create a CTE returning union of task.folder_id and folder.id
        # matching the search and thenwe join this CTE in the main query
        # to filter folders

        task_search_cond = build_search_conditions(
            payload.search,
            ["tasks.name", "tasks.label", "tasks.task_type", "e.path"],
        )

        folder_search_cond = build_search_conditions(
            payload.search,
            ["folders.name", "folders.label", "e.path"],
        )

        sql_cte.append(
            f"""
            searched AS (
                SELECT DISTINCT tasks.folder_id
                FROM project_{project_name}.tasks AS tasks
                JOIN project_{project_name}.exported_attributes as e
                ON tasks.folder_id = e.folder_id
                WHERE {task_search_cond}
                UNION
                SELECT DISTINCT folders.id AS folder_id
                FROM project_{project_name}.folders AS folders
                JOIN project_{project_name}.exported_attributes as e
                ON folders.id = e.folder_id
                WHERE {folder_search_cond}
            )
            """
        )

        sql_joins.append(
            """
            JOIN searched AS s
            ON s.folder_id = folders.id
            """
        )

    if payload.text_search:
        cte, condition = await build_text_search(
            user, project_name, "folder", payload.text_search, payload.text_search_scope
        )
        sql_cte.append(cte)
        sql_conditions.append(condition)

    #
    # Filtering by tasks
    #

    if payload.task_filter or payload.task_search:
        task_conditions = []

        if payload.task_filter:
            if tcond := build_filter(
                payload.task_filter,
                table_prefix="tasks",
                column_whitelist=TASK_ALLOWED_KEYS,
                column_map={
                    "attrib": get_resolved_attrib_expression(
                        "task", "tasks.attrib", inherited="ex.attrib"
                    )
                },
            ):
                task_conditions.append(tcond)

        if payload.task_search:
            if cond := build_search_conditions(
                payload.task_search,
                ["tasks.name", "tasks.label", "tasks.task_type", "ex.path"],
            ):
                task_conditions.append(cond)

        sql_cte.append(
            f"""
            filtered_tasks AS (
                SELECT DISTINCT tasks.folder_id
                FROM project_{project_name}.tasks AS tasks
                JOIN project_{project_name}.exported_attributes as ex
                ON tasks.folder_id = ex.folder_id
                {SQLTool.conditions(task_conditions)}
            )
            """
        )

        sql_joins.append(
            """
            JOIN filtered_tasks AS ft
            ON ft.folder_id = folders.id
            """
        )

    #
    # Filtering by folders
    #

    if payload.folder_filter:
        if fcond := build_filter(
            payload.folder_filter,
            column_whitelist=FOLDER_ALLOWED_FIELDS,
            table_prefix="folders",
            column_map={
                "attrib": get_resolved_attrib_expression(
                    "folder",
                    "folders.attrib",
                    inherited="parent_ex.attrib",
                    project="pr.attrib",
                ),
                "path": "e.path",
            },
        ):
            sql_conditions.append(fcond)
            sql_joins.extend(
                [
                    f"""
                    LEFT JOIN project_{project_name}.exported_attributes AS parent_ex
                    ON folders.parent_id = parent_ex.folder_id
                    """,
                    f"""
                    INNER JOIN public.projects AS pr
                    ON pr.name ILIKE '{project_name}'
                    """,
                ]
            )

    if payload.folder_search:
        if cond := build_search_conditions(
            payload.folder_search,
            ["folders.name", "folders.label", "e.path"],
        ):
            sql_conditions.append(cond)

    facl = await folder_access_list(user, project_name, "read")
    if facl is not None:
        cond = f"e.path like ANY ('{{ {','.join(facl)} }}')"
        sql_conditions.append(cond)

    #
    # Query
    #

    if sql_cte:
        cte = ", ".join(sql_cte)
        cte = f"WITH {cte}"
    else:
        cte = ""

    query = f"""
        {cte}
        SELECT folders.id AS folder_id
        FROM project_{project_name}.folders AS folders
        JOIN project_{project_name}.exported_attributes AS e
        ON folders.id = e.folder_id
        {" ".join(sql_joins)}
        {SQLTool.conditions(sql_conditions)}
    """
    result = set()
    async for row in Postgres.iterate(query):
        result.add(row["folder_id"])

    return FolderSearchResponse(folder_ids=list(result))

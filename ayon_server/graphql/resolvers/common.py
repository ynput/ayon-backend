from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, Literal

import strawberry
from strawberry.types.arguments import StrawberryArgumentAnnotation

from ayon_server.access.utils import folder_access_list
from ayon_server.config import ayonconfig
from ayon_server.entities.core import attribute_library
from ayon_server.entities.core.attrib import INHERITING_ENTITY_TYPES, resolve_attrib
from ayon_server.entity_search.search import build_search_cte
from ayon_server.exceptions import (
    BadRequestException,
    ForbiddenException,
    ServiceUnavailableException,
)
from ayon_server.graphql.types import Info, PageInfo
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from ayon_server.utils import SQLTool, json_dumps

from .pagination import OrderBySequence, encode_cursor

if TYPE_CHECKING:
    from ayon_server.entities import UserEntity

DEFAULT_PAGE_SIZE = 100


@strawberry.enum
class HasLinksFilter(Enum):
    NONE = "none"
    IN = "in"
    OUT = "out"
    ANY = "any"
    BOTH = "both"


@strawberry.enum
class EntityVisibility(Enum):
    ALL = "all"
    VISIBLE = "visible"
    HIDDEN = "hidden"


@strawberry.enum
class TextSearchScope(Enum):
    FOLDER = "folder"
    TASK = "task"
    PRODUCT = "product"
    VERSION = "version"
    COMMENT = "comment"


@strawberry.input
class AttributeFilterInput:
    name: str
    values: list[str]


ColumnMetadataDataType = Literal["string", "uuid", "bool", "numeric", "jsonb"]


@dataclass(frozen=True)
class ColumnMetadata:
    column_name: str
    data_type: ColumnMetadataDataType

    # These are only used if we are unpacking a JSONB field
    is_nested: bool = False
    parent_json_column: str | None = None
    json_key: str | None = None
    nested_sub_type: ColumnMetadataDataType | None = None


def argdesc(
    description: str, deprecation_reason: str | None = None
) -> StrawberryArgumentAnnotation:
    description = "\n".join([line.strip() for line in description.split("\n")])
    return strawberry.argument(
        description=description, deprecation_reason=deprecation_reason
    )


def sortdesc(sort_options: dict[str, str]) -> StrawberryArgumentAnnotation:
    """Return a textual description for sorting argument"""
    description = (
        f"Sort by one or more of {', '.join(sort_options.keys())}. "
        "Multiple keys are applied in order of precedence. "
        "Prefix a key with '-' to sort it in descending order. "
        "A single string is accepted as well."
    )
    return strawberry.argument(description=description)


ARGFirst = Annotated[int | None, argdesc("Pagination: first")]
ARGAfter = Annotated[str | None, argdesc("Pagination: first")]
ARGLast = Annotated[
    int | None,
    argdesc(
        "Return up to this many edges in reverse sort order "
        "(newest first when sorting by creation time ascending). "
        "To continue backwards, pass pageInfo.endCursor as before while "
        "pageInfo.hasPreviousPage is true. Unlike Relay, do not use startCursor."
    ),
]
ARGBefore = Annotated[
    str | None,
    argdesc(
        "Return edges before this cursor in the sort order. With last, "
        "use the previous page's pageInfo.endCursor, not startCursor, "
        "to continue backwards without repeating rows."
    ),
]
ARGIds = Annotated[list[str] | None, argdesc("List of ids to be returned")]
ARGHasLinks = Annotated[HasLinksFilter | None, argdesc("Filter by links presence")]
ARGIncludeInternalFolder = Annotated[
    bool,
    argdesc("Whether to include the AYON internal folder and its descendants"),
]
ARGTextSearch = Annotated[
    str | None,
    argdesc(
        """
        Entities with a match of `textSearchScope` for all words (paths, names,
        labels and attributes anywhere; descriptions and comments from the
        beginning of a word). Comma separates alternatives.
        """
    ),
]
ARGTextSearchScope = Annotated[
    list[TextSearchScope] | None,
    argdesc(
        """
        Entity types searched by `textSearch`, the queried type by default.
        Folders: folder, task, product, version, comment. Tasks: task, comment.
        Products: product, version, comment. Versions: version, comment.
        """
    ),
]
ARGVisibility = Annotated[
    EntityVisibility,
    argdesc(
        "Filter by visibility. VISIBLE returns only visible entities, "
        "HIDDEN returns only hidden entities, ALL (default) returns both."
    ),
]


def is_included(selection: Any) -> bool:
    """Whether the @include and @skip directives of the selection keep it."""
    directives = getattr(selection, "directives", None) or {}
    if "skip" in directives and directives["skip"].get("if"):
        return False
    if "include" in directives and not directives["include"].get("if"):
        return False
    return True


class FieldInfo:
    """Info object parser.

    Parses a strawberry.Info object and returns a list of selected fields.
    list of roots may be provided - roots will be stripped from the paths.

    List of roots must be ordered from the most specific to the most general,
    otherwise the stripping will not work.

    Paths are returned as a comma separated string.
    """

    def __init__(self, info: Info, roots: list[str] | None = None):
        self.info = info
        if roots is None:
            self.roots = []
        else:
            self.roots = roots

        def parse_fields(
            fields: list[Any],
            name: str | None = None,
        ) -> Generator[str]:
            for field in fields:
                if not is_included(field):
                    continue
                if hasattr(field, "name"):
                    fname = name + "." + field.name if name else field.name
                    yield fname
                    yield from parse_fields(field.selections, fname)

                elif hasattr(field, "selections"):
                    yield from parse_fields(field.selections, None)

        self.fields: list[str] = []
        for field in parse_fields(info.selected_fields):
            for root in self.roots:
                if field.startswith(root + "."):
                    field = field.removeprefix(root + ".")
                    break
            if field in self.fields:
                continue
            self.fields.append(field)

    def __iter__(self):
        return self.fields.__iter__()

    def __contains__(self, field: str) -> bool:
        return field in self.fields

    def has_any(self, *fields: str) -> bool:
        for field in fields:
            if field in self.fields:
                return True
        return False

    def any_endswith(self, *fields: str) -> bool:
        for field in fields:
            for f in self.fields:
                if f.split(".")[-1] == field:
                    return True
        return False

    def find_field(self, name: str) -> Any | None:
        # TODO: figure out what this thing returns

        # return SelectedField object that matches the name
        # this recursively searches the selected fields

        def _find_field(field, name: str) -> str | None:
            if not is_included(field):
                return None
            if field.name == name:
                return field
            for selection in field.selections:
                if hasattr(selection, "name"):
                    result = _find_field(selection, name)
                    if result is not None:
                        return result
            return None

        for sfield in self.info.selected_fields:
            result = _find_field(sfield, name)
            if result is not None:
                return result

        return None


async def create_folder_access_list(root, info) -> list[str] | None:
    user = info.context["user"]
    project_name = root.project_name
    # Why this was here? It doesn't make sense.
    # if root.__class__.__name__ != "ProjectNode":
    #     return None
    return await folder_access_list(user, project_name)


async def folder_subtree_condition(
    project_name: str,
    folder_ids: list[str],
    path_column: str,
) -> str:
    """Condition matching rows in the given folders or below them by path.

    `path_column` is the `exported_attributes.path` of the folder of the row.
    The paths are read from the same table: it is rebuilt after the hierarchy
    when folders move. They are inlined as constants, so postgres estimates
    their selectivity from the column statistics. A recursive CTE of the
    child folders has no statistics (200 rows assumed): with a LIMIT,
    the planner then rescans all of them for every row.
    Folders below another requested folder are already matched by it.
    """
    rows = await Postgres.fetch(
        f"""
        SELECT path FROM project_{project_name}.exported_attributes
        WHERE folder_id IN {SQLTool.id_array(folder_ids)}
        """
    )
    if not rows:
        return "FALSE"
    roots: set[str] = set()
    for path in sorted(row["path"] for row in rows):
        parts = path.split("/")
        if not any("/".join(parts[:i]) in roots for i in range(1, len(parts) + 1)):
            roots.add(path)
    conds = []
    for path in sorted(roots):
        path = path.replace("'", "''")
        conds.append(f"{path_column} = '{path}'")
        conds.append(f"starts_with({path_column}, '{path}/')")
    return f"({' OR '.join(conds)})"


def create_child_folder_ctes(
    project_name: str,
    folder_ids: list[str],
    include_self: bool = True,
) -> list[str]:
    """Create a CTE resolving folder_ids plus all of their descendant folder
    ids, by walking folders.parent_id (indexed via folder_parent_idx).

    This walks the live folders table instead of matching path strings
    against the hierarchy materialized view: a LIKE 'prefix/%' match against
    a per-row dynamic prefix can't use hierarchy_path_idx, so postgres falls
    back to scanning the whole view and can't estimate its selectivity,
    which on a project with thousands of folders skews the planner's cost
    estimate for the entire query (and, incidentally, the JIT decision that
    estimate feeds into) badly enough to dominate query time. A recursive
    walk over parent_id gives it real, estimable per-level index lookups.

    include_self=False resolves descendants only (e.g. for a "children of
    these parents" filter), without folder_ids themselves.

    NOTE: the caller must wrap the combined CTE list in "WITH RECURSIVE",
    not plain "WITH", for this CTE's self-reference to be valid SQL.

    Uses UNION, not UNION ALL: if folder_ids contains both a folder and one
    of its own descendants, that descendant's subtree would otherwise be
    reached by two different paths and recurse independently down each,
    duplicating ids (and downstream, duplicating joined result rows).
    """
    base_case = (
        f"SELECT id FROM project_{project_name}.folders "
        f"WHERE id IN {SQLTool.id_array(folder_ids)}"
        if include_self
        else f"SELECT id FROM project_{project_name}.folders "
        f"WHERE parent_id IN {SQLTool.id_array(folder_ids)}"
    )
    return [
        f"""
        child_folder_ids AS (
            {base_case}
            UNION
            SELECT f.id
            FROM project_{project_name}.folders AS f
            INNER JOIN child_folder_ids AS cf ON f.parent_id = cf.id
        )
        """,
    ]


def latest_comments_sql(project_name: str, entity_type: str, entity_id: str) -> str:
    """Subquery returning the 5 latest comments of an entity as json.

    `entity_id` is the SQL expression of the outer row's id, e.g. "tasks.id".
    """
    return f"""
        (
            SELECT json_agg(
                json_build_object(
                    'activity_id', activity_id,
                    'body', body,
                    'author', author,
                    'created_at', created_at
                )
                ORDER BY created_at DESC
            )
            FROM (
                SELECT
                    activity_id,
                    body,
                    activity_data->>'author' AS author,
                    created_at
                FROM project_{project_name}.activity_feed
                WHERE activity_type = 'comment'
                AND entity_type = '{entity_type}'
                AND reference_type = 'origin'
                AND entity_id = {entity_id}
                ORDER BY created_at DESC
                LIMIT 5
            ) latest_comments
        )
    """


def get_product_fields_block(
    product_alias: str = "products",
) -> tuple[list[str], list[str]]:
    """Return SQL columns and joins for resolving full product fields."""
    columns = [
        f"{product_alias}.id AS _product_id",
        f"{product_alias}.name AS _product_name",
        f"{product_alias}.folder_id AS _product_folder_id",
        f"{product_alias}.product_type AS _product_product_type",
        f"{product_alias}.product_base_type AS _product_product_base_type",
        f"{product_alias}.status AS _product_status",
        f"{product_alias}.tags AS _product_tags",
        f"{product_alias}.data AS _product_data",
        f"{product_alias}.active AS _product_active",
        f"{product_alias}.created_at AS _product_created_at",
        f"{product_alias}.updated_at AS _product_updated_at",
        f"{product_alias}.created_by AS _product_created_by",
        f"{product_alias}.updated_by AS _product_updated_by",
        f"{product_alias}.attrib AS _product_attrib",
    ]
    return columns, []


def get_folder_fields_block(
    project_name: str,
    folder_id_column: str,
    sql_joins: list[str],
    is_inner: bool = True,
) -> tuple[list[str], list[str]]:
    """Return SQL columns and joins for resolving full folder fields."""
    columns = [
        "folders.id AS _folder_id",
        "folders.name AS _folder_name",
        "folders.label AS _folder_label",
        "folders.folder_type AS _folder_folder_type",
        "folders.thumbnail_id AS _folder_thumbnail_id",
        "folders.parent_id AS _folder_parent_id",
        "folders.attrib AS _folder_attrib",
        "folders.data AS _folder_data",
        "folders.active AS _folder_active",
        "folders.status AS _folder_status",
        "folders.tags AS _folder_tags",
        "folders.created_at AS _folder_created_at",
        "folders.updated_at AS _folder_updated_at",
        "projects.attrib as _folder_project_attributes",
        "folder_ex.attrib as _folder_inherited_attributes",
    ]
    exported_join = "INNER" if is_inner else "LEFT"
    joins: list[str] = []

    def has_join(alias_or_table: str) -> bool:
        all_joins = sql_joins + joins
        return any(alias_or_table in j for j in all_joins)

    if not has_join(".folders"):
        joins.append(
            f"""
            INNER JOIN project_{project_name}.folders AS folders
                ON folders.id = {folder_id_column}
            """
        )

    if not has_join("folder_ex"):
        joins.append(
            f"""
            {exported_join} JOIN project_{project_name}.exported_attributes AS folder_ex
                ON folders.id = folder_ex.folder_id
            """
        )

    if not has_join("public.projects"):
        joins.append(
            f"""
            INNER JOIN public.projects AS projects
                ON projects.name ILIKE '{project_name}'
            """
        )
    return columns, joins


#
# Actual resolver
#


async def resolve[R](
    connection_type: Callable[..., R],
    edge_type,
    node_type,
    query: str,
    *,
    project_name: str | None = None,
    first: int | None = None,
    last: int | None = None,
    context: dict[str, Any] | None = None,
    order_by: OrderBySequence | None = None,
    skippable: bool = False,
) -> R:
    """Return a connection object from a query.

    `skippable`: the query was paginated with `create_pagination(skippable=True)`.
    """

    if first is not None:
        count = first
    elif last is not None:
        count = last
    else:
        count = first = DEFAULT_PAGE_SIZE

    # Label the statement: database monitoring truncates the query text,
    # so the resolver has to be recognizable from its first characters
    label = (node_type if node_type is not None else edge_type).__name__
    query = f"/* graphql {label} */ {query}"

    # fetch, not iterate: reading through a cursor keeps postgres from
    # running the query in parallel, and the query is limited to a page anyway.
    try:
        records = await Postgres.fetch(
            query, timeout=ayonconfig.postgres_read_timeout or None
        )
    except TimeoutError:
        raise ServiceUnavailableException("Database query timed out")

    edges: list[Any] = []
    last_cursor: str | None = None
    read = 0
    for record in records:
        read += 1
        # Create a standard dictionary from the record
        record_dict = dict(record)

        # Create cursor:
        # We need to do that first, because we need to get rid of
        # the cursor data from the record

        cdata = []
        for i, _ in enumerate(order_by or []):
            cdata.append(record_dict.pop(f"cursor_{i}"))
        cursor = encode_cursor(cdata)
        last_cursor = cursor

        if node_type is not None:
            try:
                node = await node_type.from_record(
                    project_name, record_dict, context=context
                )
            except ForbiddenException:
                logger.trace(f"Skipping node {node_type} due to ForbiddenException")
                continue
            edges.append(edge_type(node=node, cursor=cursor))

        else:
            # This is for entity list items. They need to be resolved,
            # But the actual node is created on the edge, not here
            try:
                payload = {**record_dict, "cursor": cursor}
                edge = await edge_type.from_record(
                    project_name, payload, context=context
                )
            except ForbiddenException:
                continue
            edges.append(edge)

        if count and count == len(edges):
            break

    has_next_page = False
    has_previous_page = False
    start_cursor = None
    end_cursor = None

    # Rows skipped above (ForbiddenException) leave the page short of edges:
    # another page may follow when rows were left unread or the query
    # returned all the rows it asked for, and it starts after the last row read.
    limit = count * 2 if skippable else count
    has_more = read < len(records) or len(records) >= limit
    if first:
        has_next_page = has_more
        has_previous_page = False  # TODO
        start_cursor = edges[0].cursor if edges else None
        end_cursor = last_cursor
    elif last:
        has_next_page = False  # TODO
        has_previous_page = has_more
        start_cursor = edges[0].cursor if edges else None
        end_cursor = last_cursor
        # edges.reverse()

    page_info = PageInfo(
        has_next_page=has_next_page,
        has_previous_page=has_previous_page,
        start_cursor=start_cursor,
        end_cursor=end_cursor,
    )

    return connection_type(edges=edges, page_info=page_info)


def get_has_links_conds(
    project_name: str,
    id_field: str,
    filter: HasLinksFilter | None,
) -> list[str]:
    if filter is None:
        return []
    if filter == HasLinksFilter.IN:
        return [f"{id_field} IN (SELECT output_id FROM project_{project_name}.links)"]
    if filter == HasLinksFilter.OUT:
        return [f"{id_field} IN (SELECT input_id FROM project_{project_name}.links)"]
    if filter == HasLinksFilter.ANY:
        # EXISTS, not IN: under OR postgres cannot turn IN into a semi-join
        # and rescans the whole links table for every candidate row
        # (unless the list happens to fit in work_mem).
        links = f"SELECT 1 FROM project_{project_name}.links AS l"
        return [
            f"""
            (
            EXISTS ({links} WHERE l.input_id = {id_field}) OR
            EXISTS ({links} WHERE l.output_id = {id_field})
            )"""
        ]
    if filter == HasLinksFilter.BOTH:
        return [
            f"{id_field} IN (SELECT output_id FROM project_{project_name}.links)",
            f"{id_field} IN (SELECT input_id FROM project_{project_name}.links)",
        ]
    if filter == HasLinksFilter.NONE:
        links = f"SELECT 1 FROM project_{project_name}.links AS l"
        return [
            f"NOT EXISTS ({links} WHERE l.input_id = {id_field})",
            f"NOT EXISTS ({links} WHERE l.output_id = {id_field})",
        ]
    raise ValueError("Wrong has_links value")


@dataclass
class ResolvedAttribExpression:
    """Resolve a single JSON value, or the full object when no name is given."""

    values: dict[str, str]

    def __call__(self, name: str | None = None) -> str:
        if name is not None:
            return self.values.get(name, "NULL::jsonb")
        if not self.values:
            return "'{}'::jsonb"
        rows = []
        for name, value in self.values.items():
            key = name.replace("'", "''")
            rows.append(f"('{key}', {value})")
        # Only drop top-level missing values, not nested JSON nulls.
        return (
            "(SELECT COALESCE(jsonb_object_agg(key, value) "
            "FILTER (WHERE value IS NOT NULL), '{}'::jsonb) "
            f"FROM (VALUES {', '.join(rows)}) AS resolved_attrib(key, value))"
        )

    def __str__(self) -> str:
        return self()


def get_resolved_attrib_expression(
    entity_type: str,
    own: str,
    *,
    inherited: str | None = None,
    project: str | None = None,
    overrides: str | None = None,
    list_attributes: Iterable[str] = (),
) -> ResolvedAttribExpression:
    """SQL equivalent of resolve_attrib(). Inputs are trusted SQL expressions.

    List items may override entity values. List-defined attributes are own-only,
    even when their names also exist in the entity's attribute definitions.
    """
    defined = {attr["name"] for attr in attribute_library[entity_type]}
    list_names = set(list_attributes)
    defaults = resolve_attrib(entity_type, None).values
    values = {}

    def literal(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    for name in sorted(defined | list_names):
        key = literal(name)
        layers = []
        if overrides is not None:
            layers.append(f"NULLIF(({overrides})->{key}, 'null'::jsonb)")
        # A list-defined attribute can preserve a stored entity JSON null,
        # just as EntityListItemEdge._entity_values does.
        own_value = f"({own})->{key}"
        if name not in list_names:
            own_value = f"NULLIF({own_value}, 'null'::jsonb)"
        layers.append(own_value)
        if name not in list_names:
            if (
                entity_type in INHERITING_ENTITY_TYPES
                and name in attribute_library.inheritable
            ):
                for layer in (inherited, project):
                    if layer is not None:
                        layers.append(f"NULLIF(({layer})->{key}, 'null'::jsonb)")
            if name in defaults:
                layers.append(f"{literal(json_dumps(defaults[name]))}::jsonb")
        value = f"COALESCE({', '.join(layers)})" if len(layers) > 1 else layers[0]
        values[name] = value
    return ResolvedAttribExpression(values)


def build_search_conditions(
    search: str,
    columns: list[str],
    *,
    version_check: bool = False,
) -> str | None:
    """Build SQL search conditions from a search string.

    The search string is split by commas (OR between comma-separated parts).
    Within each part, slugified terms are AND'd together.
    Within each term, the specified columns are OR'd together.

    Returns a SQL condition string, or None if search is empty
    or no conditions could be built.
    """
    parts = search.split(",")
    t1_conds = []

    for part in parts:
        terms = part.lower().replace("'", "''").split()
        t2_conds = []
        for term in terms:
            term = term.strip()
            term = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            if not term:
                continue
            sub_conditions = [f"{col} ILIKE '%{term}%'" for col in columns]
            if version_check:
                if term.isdigit():
                    sub_conditions.append(f"versions.version = {int(term)}")
                elif term.startswith("v") and term[1:].isdigit():
                    sub_conditions.append(f"versions.version = {int(term[1:])}")
            t2_conds.append(
                f"({SQLTool.conditions(sub_conditions, 'OR', add_where=False)})"
            )
        if t2_conds:
            t1_conds.append(f"({SQLTool.conditions(t2_conds, 'AND', add_where=False)})")

    if t1_conds:
        return f"({SQLTool.conditions(t1_conds, 'OR', add_where=False)})"

    return None


# Search rows carry the ids of the entities they belong to (see entity_search)
TEXT_SEARCH_SCOPES = {
    "folder": ["folder", "task", "product", "version", "comment"],
    "task": ["task", "comment"],
    "product": ["product", "version", "comment"],
    "version": ["version", "comment"],
}


async def build_text_search(
    user: "UserEntity",
    project_name: str,
    entity_type: str,
    text: str,
    scope: Iterable[TextSearchScope | str] | None,
) -> tuple[str, str]:
    """Return the CTE and the condition selecting entities by textSearch.

    The access to the returned entities is applied by the resolver
    conditions, `build_search_cte` leaves out hits the user cannot read,
    so they cannot reveal their texts through the entity they belong to.
    A text without searchable words matches nothing.
    """
    allowed = TEXT_SEARCH_SCOPES[entity_type]
    # GraphQL passes enum members, REST passes their values
    entity_types = [
        item.value if isinstance(item, TextSearchScope) else item
        for item in scope or [entity_type]
    ]
    if unknown := set(entity_types) - set(allowed):
        raise BadRequestException(
            f"Unknown textSearchScope for {entity_type}s: {sorted(unknown)}"
            f" (use {', '.join(allowed)})"
        )

    cte = await build_search_cte(
        user, project_name, text, entity_types=entity_types, limit=None
    )
    if not cte:
        cte = f"SELECT NULL::uuid AS {entity_type}_id WHERE FALSE"
    return (
        f"text_search_hits AS ({cte})",
        f"{entity_type}s.id IN (SELECT {entity_type}_id FROM text_search_hits)",
    )

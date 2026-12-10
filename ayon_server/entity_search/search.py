__all__ = ["build_search_cte", "search"]

import re
from typing import TYPE_CHECKING, Any

from ayon_server.exceptions import ForbiddenException
from ayon_server.helpers.hierarchy_cache import AYON_INTERNAL_FOLDER_NAME
from ayon_server.lib.postgres import Postgres

if TYPE_CHECKING:
    from ayon_server.entities import UserEntity

from .indexer import indexed_attributes

MAX_TERMS = 8
MIN_TERM_LENGTH = 2  # shorter terms match nearly everything
MIN_INFIX_LENGTH = 3  # shorter patterns cannot use the trigram index
MAX_INLINED_FOLDERS = 10000  # longer folder lists are not inlined into the query

# Every term scores by where it matches the beginning of a word: 3 in the
# names (weight A), 2 in descriptions and comments (B), 1 in user names (C),
# otherwise by where it matches anywhere: at most 0.5 in the literals (names,
# labels), 0.25 in the folder path (not for comments) or the free-text
# attributes (constant: word_similarity of long texts is slow on common
# terms). The scores are averaged over the terms. Within a tier, folders
# come first, then tasks, products and versions; among equal scores,
# the shortest literals win.
SEARCH_CTE = """
    SELECT s.*, hi.path AS folder_path,
        {score}
        + CASE s.entity_type
            WHEN 'task' THEN 0.2
            WHEN 'product' THEN 0.1
            WHEN 'version' THEN 0
            ELSE 0.3
        END AS rank
    FROM {schema}.entity_search s
    JOIN {schema}.hierarchy hi ON hi.id = s.folder_id
    LEFT JOIN {schema}.tasks t ON t.id = s.task_id
    {joins}
    WHERE {conditions}
    {filters}
    {top}
"""

# Same rule as `hasReviewables` of the versions resolver
HAS_REVIEWABLES = """EXISTS (
    SELECT 1 FROM {schema}.activity_feed af
    WHERE af.entity_type = 'version'
    AND af.activity_type = 'reviewable'
    AND af.entity_id = {version_id}
)"""

# The same as a lateral join for filtering: an EXISTS under OR becomes
# a hashed subplan over all reviewables of the project, the join is probed
# per hit and only until the limit is reached
REVIEWABLES_JOIN = """LEFT JOIN LATERAL (
        SELECT 1 AS found FROM {schema}.activity_feed af
        WHERE af.entity_type = 'version'
        AND af.activity_type = 'reviewable'
        AND af.entity_id = s.version_id
        LIMIT 1
    ) rv ON true"""

# Entity links are resolved for the top hits only
SEARCH_QUERY = """
    WITH hits AS ({search_cte})
    SELECT
        h.entity_type, h.entity_id, h.rank,
        h.folder_id, f.name AS folder_name, f.label AS folder_label,
        f.folder_type, h.folder_path,
        h.task_id, t.name AS task_name, t.label AS task_label, t.task_type,
        h.product_id, p.name AS product_name, p.product_type,
        h.version_id, v.version,
        h.version_id IS NOT NULL AND {has_reviewables} AS has_reviewables,
        a.body, a.data->>'author' AS author, a.created_at
    FROM hits h
    JOIN {schema}.folders f ON f.id = h.folder_id
    LEFT JOIN {schema}.tasks t ON t.id = h.task_id
    LEFT JOIN {schema}.products p ON p.id = h.product_id
    LEFT JOIN {schema}.versions v ON v.id = h.version_id
    LEFT JOIN {schema}.activities a ON a.id = h.activity_id
    ORDER BY h.rank DESC, length(h.literals) NULLS LAST, h.updated_at DESC NULLS LAST
"""


def sql_string(value: str) -> str:
    """Return the value as an SQL string literal.

    Relies on standard_conforming_strings (the default): backslashes are
    literal, only quotes are doubled. Postgres text cannot hold NUL.
    """
    return "'" + value.replace("\x00", "").replace("'", "''") + "'"


def sql_string_array(values: list[str]) -> str:
    return f"ARRAY[{', '.join(map(sql_string, values))}]::text[]"


def like_pattern(term: str) -> str:
    """Return a LIKE pattern matching the term at any position.

    Names are full of underscores, which LIKE would take as wildcards.
    """
    for char in "\\%_":
        term = term.replace(char, f"\\{char}")
    return f"%{term}%"


def prefix_lexeme(term: str) -> str:
    """Return the term as a quoted tsquery lexeme matching word prefixes."""
    escaped = term.replace("\\", "\\\\").replace("'", "''")
    return f"'{escaped}':*"


def parse_query(text: str) -> list[list[str]]:
    """Return the term groups of a search text: comma = OR, space = AND.

    Terms are split on characters other than letters, digits and `_-./`
    (so "bob's" finds "bob" and "sh:*" is "sh"), short terms are dropped.
    """
    groups, count = [], 0
    for part in text.split(","):
        terms = [
            term
            for term in re.split(r"[^\w./-]+", part)
            if len(term) >= MIN_TERM_LENGTH
        ][: MAX_TERMS - count]
        if terms:
            groups.append(terms)
            count += len(terms)
    return groups


async def get_path_folders(schema: str, term: str) -> str | None:
    """Return the folders whose path contains the term, as an SQL array.

    The ids are inlined: Postgres hashes a constant array, while it would
    scan an array from a subquery for every row. Folder names are ASCII,
    so the path needs no unaccent and ILIKE can use the trigram index.
    Returns None when no folder matches.
    """
    query = f"""
        SELECT folder_id FROM {schema}.exported_attributes
        WHERE path ILIKE lower(public.unaccent($1))
    """
    rows = await Postgres.fetch(query, like_pattern(term))
    if not rows:
        return None
    if len(rows) > MAX_INLINED_FOLDERS:
        # shortcut: slow for broad terms, but keeps the query size bounded
        return f"ARRAY({query.replace('$1', sql_string(like_pattern(term)))})"
    return f"'{{{','.join(str(row['folder_id']) for row in rows)}}}'::uuid[]"


def build_term(
    term: str,
    path_folders: str | None,
    *,
    hide_description: bool = False,
    attribute_types: list[str] | None = None,
) -> tuple[str, str]:
    """Return the score and the condition of one term.

    `path_folders` are the folders whose path contains the term
    (see `get_path_folders`). `hide_description` leaves out the descriptions,
    `attribute_types` limits the free-text attributes to these entity types
    (None = all).
    """
    # Underscores become hyphens, as in the index (see indexer.text_vector)
    lexeme = f"translate(public.unaccent({sql_string(prefix_lexeme(term))}), '_', '-')"
    names = f"s.search_vector @@ to_tsquery('simple', {lexeme} || 'A')"
    prose = f"s.search_vector @@ to_tsquery('simple', {lexeme} || 'B')"
    vector = f"s.search_vector @@ to_tsquery('simple', {lexeme})"
    if hide_description:
        # Weight B: descriptions of entities, but bodies of comments
        prose = f"(s.entity_type = 'comment' AND {prose})"
        others = f"s.search_vector @@ to_tsquery('simple', {lexeme} || 'AC')"
        vector = f"({others} OR {prose})"
    vector_score = f"WHEN {names} THEN 3 WHEN {prose} THEN 2 WHEN {vector} THEN 1"
    if len(term) < MIN_INFIX_LENGTH:
        return f"CASE {vector_score} ELSE 0 END", vector

    term_value = f"lower(public.unaccent({sql_string(term)}))"
    pattern = f"lower(public.unaccent({sql_string(like_pattern(term))}))"
    like = f"s.literals LIKE {pattern}"
    similarity = f"public.word_similarity({term_value}, s.literals)"
    attr_like = f"s.attributes LIKE {pattern}"
    if attribute_types is not None:
        types = sql_string_array(attribute_types)
        attr_like = f"(s.entity_type = ANY({types}) AND {attr_like})"
    infix = attr_like
    if path_folders:
        # ANY keeps it an index condition on entity_search (folder_id)
        path_match = (
            f"(s.entity_type <> 'comment' AND s.folder_id = ANY({path_folders}))"
        )
        infix = f"{path_match} OR {attr_like}"
    score = (
        f"CASE {vector_score} WHEN {like} THEN 0.5 * {similarity}"
        f" WHEN {infix} THEN 0.25 ELSE 0 END"
    )
    return score, f"({like} OR {infix} OR {vector})"


async def get_access_limits(
    user: "UserEntity | None", project_name: str
) -> dict[str, Any]:
    """Return the limits of `_build_search_cte` for what the user can read.

    Folder access as in the resolvers, tasks hidden by `show_sibling_tasks`,
    comment categories as in the activities resolver and readable attributes
    as in `graphql.utils.process_attrib_data`. No user = no limits.
    """
    # Imported here: the access modules import the entities
    from ayon_server.access.task_access import FullAccess, create_task_acl
    from ayon_server.access.utils import folder_access_list
    from ayon_server.activities.activity_categories import ActivityCategories

    if user is None or user.is_manager:
        return {}
    if user.is_guest:
        # Guests see entities through entity lists only
        raise ForbiddenException("Guests cannot use text search")

    # Access lists hold SQL array literal items (quoted), the query takes values
    folder_access = await folder_access_list(user, project_name, "read")
    limits: dict[str, Any] = {
        "folder_access": None
        if folder_access is None
        else [path.strip('"') for path in folder_access],
        "comment_categories": await ActivityCategories.get_accessible_categories(
            user, project_name=project_name
        ),
    }
    perms = user.permissions(project_name)
    if perms.attrib_read.enabled:
        limits["readable_attributes"] = perms.attrib_read.attributes
    if not perms.advanced.show_sibling_tasks:
        access_groups = user.data.get("accessGroups", {}).get(project_name, [])
        try:
            paths, assigned = await create_task_acl(project_name, access_groups)
        except FullAccess:
            pass
        else:
            limits["task_access"] = (
                sorted({path.strip('"') for path in paths}),
                user.name if assigned else None,
            )
    return limits


async def build_search_cte(
    user: "UserEntity | None",
    project_name: str,
    text: str,
    *,
    entity_types: list[str] | None = None,
    limit: int | None = 50,
    reviewables_only: bool = False,
) -> str | None:
    """Return a query selecting the best search hits the user may see.

    The rows are the `entity_search` rows with `folder_path` and `rank`.
    A term matches the beginning of a word, or (3+ characters) anywhere in
    the literals (names, labels), the folder path (not for comments) and
    the free-text attributes other than the description. All terms of a
    group must match, any group may (see `parse_query`). Accents are ignored.
    Returns None when the text has no terms.

    Hits are limited to what the user can read (see `get_access_limits`),
    `user=None` searches without limits. Nothing in the internal folder
    matches. With `limit=None`, all hits are returned unordered
    (to filter by them). `reviewables_only` leaves out versions
    without reviewables and their comments, before the limit.
    """
    return await _build_search_cte(
        project_name,
        text,
        entity_types=entity_types,
        limit=limit,
        reviewables_only=reviewables_only,
        **await get_access_limits(user, project_name),
    )


async def _build_search_cte(
    project_name: str,
    text: str,
    *,
    entity_types: list[str] | None = None,
    limit: int | None = 50,
    folder_access: list[str] | None = None,
    task_access: tuple[list[str], str | None] | None = None,
    comment_categories: list[str] | None = None,
    readable_attributes: list[str] | None = None,
    reviewables_only: bool = False,
) -> str | None:
    """`build_search_cte` with explicit limits, None = no limit.

    `folder_access` limits the rows to folder paths (LIKE patterns),
    `task_access` limits the rows of tasks and their comments to folder
    paths, or to tasks assigned to the given user, `comment_categories`
    limits the comments to these categories and uncategorized ones,
    `readable_attributes` leaves out the description and the free-text
    attributes of entity types with any other attribute.
    """
    groups = parse_query(text)
    if not groups:
        return None

    schema = f"project_{project_name}"
    path_folders = {
        term: await get_path_folders(schema, term)
        for term in {term for terms in groups for term in terms}
        if len(term) >= MIN_INFIX_LENGTH
    }
    term_access: dict[str, Any] = {}
    if readable_attributes is not None:
        term_access["hide_description"] = "description" not in readable_attributes
        term_access["attribute_types"] = [
            entity_type
            for entity_type, names in indexed_attributes().items()
            if set(names) <= set(readable_attributes)
        ]
    group_scores, group_conditions = [], []
    for terms in groups:
        scores, conditions = zip(
            *(build_term(term, path_folders.get(term), **term_access) for term in terms)
        )
        group_scores.append(f"({' + '.join(scores)}) / {len(terms)}")
        group_conditions.append(f"({' AND '.join(conditions)})")

    # Rows moved under the internal folder stay until the next sweep
    filters = [
        f"AND split_part(hi.path, '/', 1) <> {sql_string(AYON_INTERNAL_FOLDER_NAME)}"
    ]
    if entity_types:
        filters.append(f"AND s.entity_type = ANY({sql_string_array(entity_types)})")
    if folder_access is not None:
        filters.append(f"AND hi.path LIKE ANY({sql_string_array(folder_access)})")
    if task_access is not None:
        paths, assignee = task_access
        assigned = f"OR {sql_string(assignee)} = ANY(t.assignees)" if assignee else ""
        filters.append(
            f"AND (s.task_id IS NULL OR hi.path LIKE ANY({sql_string_array(paths)})"
            f" {assigned})"
        )

    joins = []
    if reviewables_only:
        joins.append(REVIEWABLES_JOIN.format(schema=schema))
        filters.append("AND (s.version_id IS NULL OR rv.found IS NOT NULL)")

    if comment_categories is not None:
        filters.append(
            f"AND (s.activity_id IS NULL OR EXISTS (SELECT 1 FROM {schema}.activities a"
            " WHERE a.id = s.activity_id AND (a.data->>'category' IS NULL"
            f" OR a.data->>'category' = ANY({sql_string_array(comment_categories)}))))"
        )

    return SEARCH_CTE.format(
        schema=schema,
        score=f"GREATEST({', '.join(group_scores)})",
        joins="\n    ".join(joins),
        # Parenthesized: the access filters below must apply to every group
        conditions=f"({' OR '.join(group_conditions)})",
        filters="\n    ".join(filters),
        top=""
        if limit is None
        else (
            "ORDER BY rank DESC, length(s.literals) NULLS LAST,"
            f" s.updated_at DESC NULLS LAST LIMIT {int(limit)}"
        ),
    )


async def search(
    user: "UserEntity | None",
    project_name: str,
    text: str,
    *,
    entity_types: list[str] | None = None,
    limit: int = 50,
    reviewables_only: bool = False,
) -> list[dict[str, Any]]:
    """Return the best matches the user may see, with the entities they belong to.

    See `build_search_cte` for the arguments.
    """
    cte = await build_search_cte(
        user,
        project_name,
        text,
        entity_types=entity_types,
        limit=limit,
        reviewables_only=reviewables_only,
    )
    if not cte:
        return []

    schema = f"project_{project_name}"
    query = SEARCH_QUERY.format(
        search_cte=cte,
        schema=schema,
        has_reviewables=HAS_REVIEWABLES.format(
            schema=schema, version_id="h.version_id"
        ),
    )
    rows = await Postgres.fetch(query)
    return [dict(row) for row in rows]

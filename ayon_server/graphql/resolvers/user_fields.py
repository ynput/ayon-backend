"""Fields the users can be sorted and filtered by.

Most of what the clients show about a user is derived from `users.data`
(see UserNode), which also stores secrets. It cannot be queried directly:
only the expressions defined here end up in the SQL.
"""

import json
from typing import Literal, NamedTuple

from ayon_server.entities.user import INVITE_TTL
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.helpers.auth_utils import AuthUtils
from ayon_server.sqlfilter import (
    TEXT_OPERATORS,
    QueryCondition,
    QueryFilter,
    build_filter,
    create_path_from_key,
)
from ayon_server.utils import SQLTool

#
# SQL expressions
#

ACCESS_LEVEL = """(CASE
    WHEN users.data->>'isAdmin' = 'true' THEN 'admin'
    WHEN users.data->>'isService' = 'true' THEN 'service'
    WHEN users.data->>'isManager' = 'true' THEN 'manager'
    ELSE 'user'
END)"""

USER_POOL = "(NULLIF(users.data->>'userPool', ''))"

HAS_PASSWORD = "(COALESCE(users.data->>'password', '') <> '')"

INVITATION = f"""(CASE
    WHEN users.data->>'inviteAcceptedAt' IS NOT NULL THEN 'accepted'
    WHEN users.data->'inviteRequest'->>'time' IS NULL THEN 'none'
    WHEN (users.data->'inviteRequest'->>'time')::numeric
        < EXTRACT(EPOCH FROM NOW()) - {INVITE_TTL} THEN 'expired'
    ELSE 'pending'
END)"""


def _json_array(expression: str) -> str:
    """Anything else than an array (e.g. a missing value) is an empty array"""
    return (
        f"(CASE WHEN jsonb_typeof({expression}) = 'array' "
        f"THEN {expression} ELSE '[]'::jsonb END)"
    )


DEFAULT_ACCESS_GROUPS = (
    "(ARRAY(SELECT jsonb_array_elements_text("
    + _json_array("users.data->'defaultAccessGroups'")
    + ")))"
)


def _access_groups(projects: list[str]) -> str:
    """Access groups the user has in any of the projects (all without a list).

    The projects have to be validated by the caller.
    """
    where = f"WHERE ag.project IN {SQLTool.array(projects)}" if projects else ""
    return f"""(ARRAY(
        SELECT jsonb_array_elements_text({_json_array("ag.groups")})
        FROM jsonb_each(
            CASE WHEN jsonb_typeof(users.data->'accessGroups') = 'object'
            THEN users.data->'accessGroups' ELSE '{{}}'::jsonb END
        ) AS ag(project, groups)
        {where}
    ))"""


#
# Sorting
#

ACCESS_LEVEL_RANK = (
    f"(array_position(ARRAY['admin', 'manager', 'user', 'service'], {ACCESS_LEVEL}))"
)

INVITATION_RANK = (
    f"(array_position(ARRAY['none', 'expired', 'pending', 'accepted'], {INVITATION}))"
)

# Expressions of each sort key. Booleans are cast to integers and texts
# end with ::text, so the cursor values are compared as the right type.
# The license is sorted by its label, see get_user_sort_expressions
SORT_OPTIONS: dict[str, list[str]] = {
    "name": ["users.name"],
    "fullName": ["(users.attrib->>'fullName')::text"],
    "email": ["(users.attrib->>'email')::text"],
    "userPool": [],
    # Inactive users follow the active ones of the same level
    "accessLevel": [ACCESS_LEVEL_RANK, "((NOT users.active)::integer)"],
    "defaultAccessGroups": [f"(array_to_string({DEFAULT_ACCESS_GROUPS}, ', '))::text"],
    "hasPassword": [f"({HAS_PASSWORD}::integer)"],
    "active": ["(users.active::integer)"],
    "invitation": [INVITATION_RANK],
}

# Only managers can see these fields of other users (see UserNode)
MANAGER_ONLY_SORT_OPTIONS = {"email", "hasPassword"}


async def get_user_sort_expressions(sort_key: str, is_manager: bool) -> list[str]:
    if sort_key not in SORT_OPTIONS:
        raise BadRequestException(f"Invalid sort_by value: {sort_key}")
    if sort_key in MANAGER_ONLY_SORT_OPTIONS and not is_manager:
        raise ForbiddenException(f"Only managers can sort users by {sort_key}")
    if sort_key == "userPool":
        return await _get_user_pool_sort_expressions()
    return SORT_OPTIONS[sort_key]


async def _get_user_pool_sort_expressions() -> list[str]:
    """Licenses by label, then the ones which no longer exist, then no license"""

    def quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    whens = " ".join(
        f"WHEN {quote(pool.id)} THEN {quote(pool.label)}"
        for pool in await AuthUtils.get_user_pools()
    )
    if not whens:
        return [f"(({USER_POOL} IS NULL)::integer)"]
    label = f"(CASE {USER_POOL} {whens} END)"
    rank = (
        f"(CASE WHEN {label} IS NOT NULL THEN 0 "
        f"WHEN {USER_POOL} IS NOT NULL THEN 1 ELSE 2 END)"
    )
    return [rank, f"{label}::text"]


#
# Filtering
#


class FilterField(NamedTuple):
    type: Literal["text", "boolean", "list"]
    manager_only: bool = False


# By the path create_path_from_key returns: the first element is in snake_case
FILTER_FIELDS: dict[str, FilterField] = {
    "name": FilterField("text"),
    "attrib.fullName": FilterField("text"),
    "attrib.email": FilterField("text", manager_only=True),
    "user_pool": FilterField("text"),
    "access_level": FilterField("text"),
    "access_groups": FilterField("list"),
    "default_access_groups": FilterField("list"),
    "has_password": FilterField("boolean", manager_only=True),
    "active": FilterField("boolean"),
    "invitation": FilterField("text"),
}

FILTER_DESCRIPTION = """
Filter users using QueryFilter. Keys: name, attrib.fullName, userPool,
accessLevel (admin, service, manager, user), accessGroups (in any project),
defaultAccessGroups, active, invitation (none, pending, accepted, expired)
and for managers also attrib.email and hasPassword.
"""

FILTER_OPERATORS: dict[str, set[str]] = {
    "text": {"eq", "ne", "in", "notin", "isnull", "notnull", *TEXT_OPERATORS} - {"re"},
    "boolean": {"eq", "ne"},
    "list": {
        "eq",  # with an empty list
        "ne",
        "includes",
        "excludes",
        "includesall",
        "excludesall",
        "includesany",
        "excludesany",
    },
}


# The other operators compare with a list
SCALAR_OPERATORS: dict[str, set[str]] = {
    "text": FILTER_OPERATORS["text"] - {"in", "notin"},
    "list": {"includes", "excludes"},
}


def _validate_condition(condition: QueryCondition, is_manager: bool) -> None:
    key = ".".join(create_path_from_key(condition.key))
    field = FILTER_FIELDS.get(key)
    if field is None:
        raise BadRequestException(f"Invalid filter key: {condition.key}")
    if field.manager_only and not is_manager:
        raise ForbiddenException(f"Only managers can filter users by {condition.key}")

    operator, value = condition.operator, condition.value
    if operator not in FILTER_OPERATORS[field.type]:
        raise BadRequestException(f"Invalid operator for {condition.key}: {operator}")
    if operator in ("isnull", "notnull"):
        return

    if field.type == "boolean":
        is_valid = isinstance(value, bool)
    elif isinstance(value, list):
        is_valid = all(isinstance(v, str) for v in value)
        if operator in ("eq", "ne"):
            # tells whether a list is empty
            is_valid = field.type == "list" and not value
    else:
        is_valid = isinstance(value, str) and operator in SCALAR_OPERATORS[field.type]
    if not is_valid:
        raise BadRequestException(f"Invalid filter value for {condition.key}")


def _validate_filter(query_filter: QueryFilter, is_manager: bool) -> None:
    for condition in query_filter.conditions:
        if isinstance(condition, QueryFilter):
            _validate_filter(condition, is_manager)
        else:
            _validate_condition(condition, is_manager)


def build_user_filter(
    filter: str,
    *,
    is_manager: bool,
    projects: list[str],
) -> str | None:
    """Return the SQL condition of a QueryFilter (as JSON) on users.

    With `projects`, access groups in other projects are not visible
    in the results, so they are not matched either.
    """
    try:
        query_filter = QueryFilter.model_validate(json.loads(filter))
        _validate_filter(query_filter, is_manager)
        return build_filter(
            query_filter,
            table_prefix="users",
            column_whitelist=[key.split(".")[0] for key in FILTER_FIELDS],
            column_map={
                "user_pool": USER_POOL,
                "access_level": ACCESS_LEVEL,
                "access_groups": _access_groups(projects),
                "default_access_groups": DEFAULT_ACCESS_GROUPS,
                "has_password": HAS_PASSWORD,
                "invitation": INVITATION,
            },
        )
    except (ValueError, TypeError, AttributeError) as e:
        raise BadRequestException(f"Invalid users filter: {e}") from e

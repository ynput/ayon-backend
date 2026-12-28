"""Fields the users can be sorted and filtered by.

Most of what the clients show about a user is derived from `users.data`
(see UserNode), which also stores secrets. It cannot be queried directly:
only the expressions defined here end up in the SQL.
"""

import json
import math
from typing import Any, Literal, NamedTuple

from ayon_server.entities.core.attrib import attribute_library
from ayon_server.entities.user import INVITE_TTL
from ayon_server.exceptions import BadRequestException, ForbiddenException
from ayon_server.helpers.auth_utils import AuthUtils
from ayon_server.sqlfilter import (
    PATH_ELEMENT_REGEX,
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


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


#
# Attributes
#

# Other users only see these attributes of a user (see UserNode)
PUBLIC_ATTRIBUTES = {"fullName"}

# Attributes of the other types (dict...) cannot be sorted or filtered
JSON_TYPES = {
    "string": "string",
    "datetime": "string",
    "integer": "number",
    "float": "number",
    "boolean": "boolean",
    "list_of_strings": "array",
    "list_of_integers": "array",
}


def _get_user_attribute(name: str) -> dict[str, Any] | None:
    """Definition of an attribute with the user scope, of a supported type.

    The name goes to the SQL, so it has to be a plain identifier.
    """
    if not PATH_ELEMENT_REGEX.match(name):
        return None
    if not attribute_library.is_valid("user", name):
        return None
    attribute = attribute_library.by_name_scoped("user", name)
    return attribute if attribute.get("type", "string") in JSON_TYPES else None


def _attribute_value(name: str | None) -> str:
    """JSON value of a user attribute (validated by the caller).

    The type of an attribute can change. A value of another type,
    which could not be compared, is the same as a missing one.
    """
    attribute = _get_user_attribute(name or "") or {}
    type_ = attribute.get("type", "string")
    value = f"users.attrib->'{name}'"
    return f"(CASE WHEN jsonb_typeof({value}) = '{JSON_TYPES[type_]}' THEN {value} END)"


def _get_attribute_sort_expression(attribute: dict[str, Any]) -> str:
    value = _attribute_value(attribute["name"])
    text = f"({value} #>> '{{}}')"
    type_ = attribute.get("type", "string")

    if type_.startswith("list_of_"):
        # an empty list is a missing value
        items = f"SELECT jsonb_array_elements_text({value})"
        return f"(NULLIF(array_to_string(ARRAY({items}), ', '), ''))::text"
    if enum := attribute.get("enum"):
        # in the order of the options, then the values which are not one of them
        whens = " ".join(
            f"WHEN {_quote(str(item['value']))} THEN {index}"
            for index, item in enumerate(enum)
        )
        return (
            f"(CASE WHEN COALESCE({text}, '') <> '' "
            f"THEN (CASE {text} {whens} ELSE {len(enum)} END) END)"
        )
    if type_ in ("integer", "float"):
        return f"({text})::double precision"
    if type_ == "boolean":
        # not set is the same as false, as in the filter
        return f"((COALESCE({text}, '') = 'true')::integer)"
    return f"(NULLIF({text}, ''))::text"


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
    if sort_key.startswith("attrib."):
        name = sort_key.removeprefix("attrib.")
        attribute = _get_user_attribute(name)
        if attribute is None:
            raise BadRequestException(f"Invalid sort_by value: {sort_key}")
        if name not in PUBLIC_ATTRIBUTES and not is_manager:
            raise ForbiddenException(f"Only managers can sort users by {sort_key}")
        return [_get_attribute_sort_expression(attribute)]
    if sort_key not in SORT_OPTIONS:
        raise BadRequestException(f"Invalid sort_by value: {sort_key}")
    if sort_key in MANAGER_ONLY_SORT_OPTIONS and not is_manager:
        raise ForbiddenException(f"Only managers can sort users by {sort_key}")
    if sort_key == "userPool":
        return await _get_user_pool_sort_expressions()
    return SORT_OPTIONS[sort_key]


async def _get_user_pool_sort_expressions() -> list[str]:
    """Licenses by label, then the ones which no longer exist, then no license"""

    whens = " ".join(
        f"WHEN {_quote(pool.id)} THEN {_quote(pool.label)}"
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
    type: Literal["text", "datetime", "number", "boolean", "list", "integer_list"]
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
and for managers also hasPassword, attrib.email and the other user attributes
(attrib.<name>).
"""

# By the type of the attribute
ATTRIBUTE_FILTER_FIELDS: dict[str, FilterField] = {
    "string": FilterField("text", manager_only=True),
    # stored as ISO strings
    "datetime": FilterField("datetime", manager_only=True),
    "integer": FilterField("number", manager_only=True),
    "float": FilterField("number", manager_only=True),
    "boolean": FilterField("boolean", manager_only=True),
    "list_of_strings": FilterField("list", manager_only=True),
    "list_of_integers": FilterField("integer_list", manager_only=True),
}

COMPARISONS = {"lt", "lte", "gt", "gte"}
SCALAR_FILTER_OPERATORS = {"eq", "ne", "in", "notin", "isnull", "notnull"}
LIST_FILTER_OPERATORS = {
    "eq",  # with an empty list
    "ne",
    "includes",
    "excludes",
    "includesall",
    "excludesall",
    "includesany",
    "excludesany",
}

FILTER_OPERATORS: dict[str, set[str]] = {
    "text": SCALAR_FILTER_OPERATORS | (set(TEXT_OPERATORS) - {"re"}),
    "datetime": SCALAR_FILTER_OPERATORS | COMPARISONS,
    "number": SCALAR_FILTER_OPERATORS | COMPARISONS,
    "boolean": {"eq", "ne"},
    "list": LIST_FILTER_OPERATORS,
    "integer_list": LIST_FILTER_OPERATORS,
}


# These compare with a list, the other ones with a single value.
# `eq` and `ne` with an empty list tell whether a list is empty
LIST_VALUE_OPERATORS = {
    "in",
    "notin",
    "includesall",
    "excludesall",
    "includesany",
    "excludesany",
}


def _get_filter_field(key: str) -> FilterField | None:
    if field := FILTER_FIELDS.get(key):
        return field
    if not key.startswith("attrib."):
        return None
    attribute = _get_user_attribute(key.removeprefix("attrib."))
    if attribute is None:
        return None
    return ATTRIBUTE_FILTER_FIELDS[attribute.get("type", "string")]


def _is_valid_value(type_: str, value: Any) -> bool:
    if type_ == "boolean":
        return isinstance(value, bool)
    if type_ == "integer_list":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_ == "number":
        return (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
        )
    return isinstance(value, str)


def _validate_condition(condition: QueryCondition, is_manager: bool) -> FilterField:
    key = ".".join(create_path_from_key(condition.key))
    field = _get_filter_field(key)
    if field is None:
        raise BadRequestException(f"Invalid filter key: {condition.key}")
    if field.manager_only and not is_manager:
        raise ForbiddenException(f"Only managers can filter users by {condition.key}")

    operator, value = condition.operator, condition.value
    if operator not in FILTER_OPERATORS[field.type]:
        raise BadRequestException(f"Invalid operator for {condition.key}: {operator}")
    if operator in ("isnull", "notnull"):
        return field

    if operator in LIST_VALUE_OPERATORS:
        is_valid = isinstance(value, list) and all(
            _is_valid_value(field.type, item) for item in value
        )
    elif operator in ("eq", "ne") and field.type in ("list", "integer_list"):
        is_valid = value == []
    else:
        is_valid = _is_valid_value(field.type, value)
    if not is_valid:
        raise BadRequestException(f"Invalid filter value for {condition.key}")
    return field


# build_filter casts the numbers of these to a 32-bit integer, which rounds or fails.
# A condition per value compares them as JSON: how to join them and their operator
NUMBER_LIST_OPERATORS: dict[
    tuple[str, str],
    tuple[Literal["and", "or"], Literal["eq", "ne", "includes", "excludes"]],
] = {
    ("number", "in"): ("or", "eq"),
    ("number", "notin"): ("and", "ne"),
    ("integer_list", "includesany"): ("or", "includes"),
    ("integer_list", "excludesany"): ("and", "excludes"),
}


def _validate_filter(query_filter: QueryFilter, is_manager: bool) -> QueryFilter:
    """Return the filter in the form build_filter can compare"""
    conditions: list[QueryCondition | QueryFilter] = []
    for condition in query_filter.conditions:
        if isinstance(condition, QueryFilter):
            conditions.append(_validate_filter(condition, is_manager))
            continue
        field = _validate_condition(condition, is_manager)
        values = condition.value
        per_value = NUMBER_LIST_OPERATORS.get((field.type, condition.operator))
        if per_value and isinstance(values, list) and values:
            join, operator = per_value
            conditions.append(
                QueryFilter(
                    operator=join,
                    conditions=[
                        QueryCondition(key=condition.key, operator=operator, value=v)
                        for v in values
                    ],
                )
            )
        else:
            conditions.append(condition)
    return QueryFilter(operator=query_filter.operator, conditions=conditions)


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
        query_filter = _validate_filter(query_filter, is_manager)
        return build_filter(
            query_filter,
            table_prefix="users",
            column_whitelist=[key.split(".")[0] for key in FILTER_FIELDS],
            column_map={
                "attrib": _attribute_value,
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

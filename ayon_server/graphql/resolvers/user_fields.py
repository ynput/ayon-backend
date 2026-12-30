"""Fields to sort and filter the users by (mostly for managers, see get_users).

Most of what the clients show about a user is derived from `users.data`
(see UserNode). The column itself is not in the whitelist of the filter,
because it also stores secrets.
"""

from ayon_server.entities.user import INVITE_TTL
from ayon_server.exceptions import BadRequestException
from ayon_server.graphql.resolvers.sorting import get_attrib_sort_case
from ayon_server.helpers.auth_utils import AuthUtils
from ayon_server.sqlfilter import QueryFilter, build_filter
from ayon_server.utils import json_loads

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

# The groups can also be missing or null
DEFAULT_ACCESS_GROUPS = """(ARRAY(
    SELECT jsonb_path_query(
        users.data, '$.defaultAccessGroups[*] ? (@ != null)'
    ) #>> '{}'
))"""

# In any project
ACCESS_GROUPS = """(ARRAY(
    SELECT jsonb_path_query(
        users.data, '$.accessGroups.*[*] ? (@ != null)'
    ) #>> '{}'
))"""

SORT_OPTIONS: dict[str, str] = {
    "name": "users.name",
    "fullName": "users.attrib->>'fullName'",
    "email": "users.attrib->>'email'",
    "userPool": USER_POOL,  # by the label, see get_user_sort_expression
    "accessLevel": (
        "(array_position("
        f"ARRAY['admin', 'manager', 'user', 'service'], {ACCESS_LEVEL}))"
    ),
    "defaultAccessGroups": f"array_to_string({DEFAULT_ACCESS_GROUPS}, ', ')",
    "hasPassword": f"({HAS_PASSWORD}::integer)",
    "active": "(users.active::integer)",
    "invitation": (
        "(array_position("
        f"ARRAY['none', 'expired', 'pending', 'accepted'], {INVITATION}))"
    ),
}

# Added to the columns of the users table for the statistics
STATS_COLUMNS = {
    "access_level": ACCESS_LEVEL,
    "default_access_groups": DEFAULT_ACCESS_GROUPS,
    "has_password": HAS_PASSWORD,
    "invitation": INVITATION,
}

FILTER_COLUMNS = [
    "name",
    "active",
    "attrib",
    "user_pool",
    "access_level",
    "access_groups",
    "default_access_groups",
    "has_password",
    "invitation",
]

FILTER_DESCRIPTION = """
Filter users using QueryFilter (managers only). Keys: name, active,
attrib.<name>, userPool, accessLevel (admin, service, manager, user),
accessGroups (in any project), defaultAccessGroups, hasPassword
and invitation (none, pending, accepted, expired).
"""


async def get_user_sort_expression(sort_key: str) -> str:
    if sort_key.startswith("attrib."):
        return await get_attrib_sort_case(sort_key[7:], "users.attrib")
    if sort_key not in SORT_OPTIONS:
        raise BadRequestException(f"Invalid sort_by value: {sort_key}")
    if sort_key == "userPool" and (pools := await AuthUtils.get_user_pools()):
        whens = " ".join(
            "WHEN '{}' THEN '{}'".format(
                pool.id.replace("'", "''"), pool.label.replace("'", "''")
            )
            for pool in pools
        )
        return f"(CASE {USER_POOL} {whens} END)"
    return SORT_OPTIONS[sort_key]


def build_user_filter(filter: str) -> str | None:
    """Return the SQL condition of a QueryFilter (as JSON) on users"""
    return build_filter(
        QueryFilter(**json_loads(filter)),
        table_prefix="users",
        column_whitelist=FILTER_COLUMNS,
        column_map={
            "user_pool": USER_POOL,
            "access_level": ACCESS_LEVEL,
            "access_groups": ACCESS_GROUPS,
            "default_access_groups": DEFAULT_ACCESS_GROUPS,
            "has_password": HAS_PASSWORD,
            "invitation": INVITATION,
        },
    )

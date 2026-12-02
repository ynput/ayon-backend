import datetime
from typing import Annotated

from ayon_server.constraints import Constraints
from ayon_server.graphql.connections import EventsConnection
from ayon_server.graphql.edges import EventEdge
from ayon_server.graphql.nodes.event import EventNode
from ayon_server.graphql.resolvers.common import (
    ARGAfter,
    ARGBefore,
    ARGFirst,
    ARGIds,
    ARGLast,
    FieldInfo,
    argdesc,
    resolve,
)
from ayon_server.graphql.resolvers.pagination import create_pagination
from ayon_server.graphql.types import Info
from ayon_server.types import (
    validate_name_list,
    validate_topic_list,
    validate_user_name_list,
)
from ayon_server.utils import SQLTool, slugify


async def get_events(
    root,
    info: Info,
    ids: ARGIds = None,
    topics: Annotated[list[str] | None, argdesc("List of topics")] = None,
    projects: Annotated[list[str] | None, argdesc("List of projects")] = None,
    users: Annotated[list[str] | None, argdesc("List of users")] = None,
    states: Annotated[
        list[str] | None, argdesc("List of states (deprecated. use statuses)")
    ] = None,
    statuses: Annotated[list[str] | None, argdesc("List of statuses")] = None,
    has_children: Annotated[bool | None, argdesc("Has children")] = None,
    older_than: Annotated[str | None, argdesc("Timestamp")] = None,
    newer_than: Annotated[str | None, argdesc("Timestamp")] = None,
    filter: str | None = None,
    includeLogs: Annotated[bool, argdesc("Include logs in the response")] = False,
    first: ARGFirst = None,
    after: ARGAfter = None,
    last: ARGLast = None,
    before: ARGBefore = None,
) -> EventsConnection:
    """Return a list of events."""

    user = info.context["user"]
    if user.is_guest:
        return EventsConnection(edges=[])
    sql_conditions = []

    if ids is not None:
        sql_conditions.append(f"id IN {SQLTool.id_array(ids)}")
    elif not user.is_manager:
        users = [user.name]

    if topics is not None:
        if not topics:
            return EventsConnection()
        topics = validate_topic_list(topics)
        # Not LIKE ANY: Postgres uses the btree index for a topic
        # without wildcards only when it is a separate condition
        topic_conds = [f"topic LIKE '{topic}'" for topic in topics]
        sql_conditions.append(f"({' OR '.join(topic_conds)})")
    elif not includeLogs:
        sql_conditions.append("NOT topic LIKE 'log.%'")

    if projects is not None:
        if not projects:
            return EventsConnection()
        projects = validate_name_list(projects)
        sql_conditions.append(f"project_name IN {SQLTool.array(projects)}")
    if users is not None:
        if not users:
            return EventsConnection()
        users = validate_user_name_list(users)
        sql_conditions.append(f"user_name IN {SQLTool.array(users)}")

    # states is deprecated
    statuses = statuses or states
    if statuses is not None:
        if not statuses:
            return EventsConnection()
        statuses = validate_name_list(statuses)
        sql_conditions.append(f"status IN {SQLTool.array(statuses)}")

    if older_than:
        _ = datetime.datetime.fromisoformat(older_than)
        sql_conditions.append(f"created_at < '{older_than}'")

    if newer_than:
        _ = datetime.datetime.fromisoformat(newer_than)
        sql_conditions.append(f"created_at > '{newer_than}'")

    if has_children is not None:
        if has_children:
            sql_conditions.append("id IN (SELECT depends_on FROM public.events)")
        else:
            sql_conditions.append("id NOT IN (SELECT depends_on FROM public.events)")

    if filter:
        elms = slugify(filter, make_set=True, split_chars=" ")
        search_cols = ["topic", "project_name", "user_name", "description"]
        lconds = []
        for elm in elms:
            if len(elm) < 3:
                continue

            lconds.append(
                f"""({" OR ".join([f"{col} LIKE '%{elm}%'" for col in search_cols])})"""
            )

        if lconds:
            sql_conditions.extend(lconds)

    order_by = ["creation_order"]
    ordering, paging_conds, cursor = create_pagination(
        order_by,
        first,
        after,
        last,
        before,
    )
    sql_conditions.append(paging_conds)

    if (event_history := await Constraints.check("eventHistory")) is not None:
        event_history = event_history or 7
        sql_conditions.append(f"updated_at > NOW() - INTERVAL '{event_history} days'")

    columns = [
        "id",
        "hash",
        "topic",
        "project_name",
        "user_name",
        "sender",
        "depends_on",
        "status",
        "retries",
        "description",
        "summary",
        "created_at",
        "updated_at",
    ]
    # Payloads can be large: loading them for every event blocks the server
    if FieldInfo(info).any_endswith("payload"):
        # As text: event_from_record decodes one payload at a time,
        # decoding all of them at once triggers full garbage collections
        columns.append("payload::text AS payload")

    query = f"""
        SELECT {cursor}, {", ".join(columns)} FROM public.events
        {SQLTool.conditions(sql_conditions)}
        {ordering}
    """

    return await resolve(
        EventsConnection,
        EventEdge,
        EventNode,
        query,
        first=first,
        last=last,
        context=info.context,
        order_by=order_by,
    )

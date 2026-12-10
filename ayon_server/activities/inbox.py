"""The inbox of a user and the `inbox.message` event.

Every user an activity refers to (mentioned, watching, related to the entity)
gets an `inbox.message` event, and the same activities fill their inbox, split
into an important part and the rest. AYON's rule: mentions and watched entities
are important, status changes are not.

`NotificationRouting` lets an addon decide, per recipient, which part of the
inbox a new activity goes to and whether the client may show a system
notification for it. The decision is made once, when the activity is created,
and stored on the user's reference (`data.important`), so the inbox reads it
like any other column and a later change of the addon's rules applies to new
activities only.
"""

__all__ = [
    "INBOX_IMPORTANCE",
    "ActivityNotification",
    "NotificationRoute",
    "NotificationRouting",
    "dispatch_inbox_messages",
    "inbox_importance_condition",
    "is_important",
    "route_notification",
]

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ayon_server.activities.models import ActivityOrigin
from ayon_server.events.eventstream import EventStream
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import log_traceback

IMPORTANT_REFERENCE_TYPES = frozenset({"mention", "watching"})

# AYON's rule, is_important() for a row of activity_feed read as `t`
DEFAULT_IMPORTANCE = (
    "t.reference_type IN ('mention', 'watching') AND t.activity_type != 'status.change'"
)

# What was decided for the row when it was created, or AYON's rule
INBOX_IMPORTANCE = (
    f"COALESCE((t.reference_data->>'important')::boolean, ({DEFAULT_IMPORTANCE}))"
)


def is_important(activity_type: str, reference_type: str) -> bool:
    return (
        reference_type in IMPORTANT_REFERENCE_TYPES and activity_type != "status.change"
    )


def inbox_importance_condition(*, important: bool) -> str:
    """The rows of the important (or of the other) part of an inbox.

    For a query that reads `activity_feed` as `t`.
    """
    return f"({INBOX_IMPORTANCE})" if important else f"NOT ({INBOX_IMPORTANCE})"


@dataclass(frozen=True)
class ActivityNotification:
    """A new activity and the users it is for."""

    project_name: str
    activity_id: str
    activity_type: str
    author: str | None
    recipients: Mapping[str, str]
    """User name -> the reference type that brings the activity to them. A user
    has one reference per activity: `mention` before `watching` before
    `relation`."""
    roles: Mapping[str, str] = field(default_factory=dict)
    """User name -> how the user is related to the entity, `assignee` or
    `author` (of a version), also when the reference type is another."""
    origin: ActivityOrigin | None = None
    """The entity the activity is on, as the activity stores it."""


@dataclass(frozen=True)
class NotificationRoute:
    """How one recipient gets one activity. None keeps AYON's own rule."""

    important: bool | None = None
    """The important part of the inbox, or the other one."""
    desktop: bool | None = None
    """Whether the client may show a system notification or a toast. With None
    it shows them for important messages, when the user enabled them."""


class NotificationRouting:
    """Lets an addon decide how the recipients of a new activity are notified.

    The addon replaces `route` when it is installed and puts the original back
    when it goes away. While the original is in place, AYON does not call it and
    every recipient follows AYON's rule.
    """

    @classmethod
    async def route(
        cls, notification: ActivityNotification
    ) -> Mapping[str, NotificationRoute]:
        """Decide how each recipient of a new activity is notified.

        The result maps a user name, one of the keys of
        `notification.recipients`, to the route of that user. A user who is not
        in the result follows AYON's rule, and so does a field of a route left
        as None. With the recipients `{"alice": "mention", "bob": "relation"}`,
        the result `{"alice": NotificationRoute(important=False)}` puts alice's
        message in the other part of her inbox and leaves everything else to
        AYON: whether alice gets a system notification, and the whole message
        to bob.

        Called once per activity, before the activity and its references are
        stored: keep it to a query or two.
        """
        _ = notification
        return {}


# Routing is skipped (no savepoint) while this original is in place
_AYON_ROUTE = NotificationRouting.__dict__["route"]


async def route_notification(
    notification: ActivityNotification,
) -> Mapping[str, NotificationRoute]:
    """User name -> route, as the addon decides it (`NotificationRouting.route`).

    Empty, so AYON's rule for every recipient, when no addon routes
    notifications or when the addon fails. A savepoint keeps a failed query of
    the addon from aborting the transaction that creates the activity.
    """
    if NotificationRouting.__dict__["route"] is _AYON_ROUTE:
        return {}
    try:
        async with Postgres.acquire() as conn, conn.transaction():
            return await NotificationRouting.route(notification)
    except Exception:
        log_traceback("Notification routing failed, using AYON's rule")
        return {}


async def dispatch_inbox_messages(
    *,
    project_name: str,
    activity_id: str,
    activity_type: str,
    body: str,
    recipients: Mapping[str, str],
    routes: Mapping[str, NotificationRoute] | None = None,
    origin: ActivityOrigin | None = None,
    parents: Sequence[ActivityOrigin] = (),
    user_name: str | None,
) -> None:
    """Tell the recipients about a new activity.

    `recipients` maps a user name to the reference type that brings the
    activity to them, `routes` a user name to the route decided for them (see
    `NotificationRouting.route`). Users who get the same message share one
    event.
    """

    routes = routes or {}
    groups: dict[tuple[bool, bool | None], list[str]] = {}
    for name, reference_type in recipients.items():
        route = routes.get(name, NotificationRoute())
        important = route.important
        if important is None:
            important = is_important(activity_type, reference_type)
        groups.setdefault((important, route.desktop), []).append(name)

    # important messages first, as they always were
    for (important, desktop), names in sorted(
        groups.items(), key=lambda item: not item[0][0]
    ):
        summary: dict[str, Any] = {
            "activityId": activity_id,
            "activityType": activity_type,
            "isImportant": important,
        }
        if desktop is not None:
            summary["desktopEnabled"] = desktop
        # where it happened, so a client can say it without loading the activity
        if origin:
            summary["origin"] = origin
            summary["parents"] = list(parents)
        await EventStream.dispatch(
            "inbox.message",
            project=project_name,
            description=body.split("\n")[0],
            summary=summary,
            recipients=names,
            store=False,
            user=user_name,
        )

"""The inbox of a user and the `inbox.message` event.

Every user an activity refers to (mentioned, watching, related to the entity)
gets an `inbox.message` event, and the same activities fill their inbox, split
into an important part and the rest. One rule decides both: mentions and
watched entities are important, status changes are not.
"""

__all__ = [
    "INBOX_IMPORTANCE",
    "dispatch_inbox_messages",
    "inbox_importance_condition",
    "is_important",
]

from collections.abc import Mapping, Sequence

from ayon_server.events.eventstream import EventStream

IMPORTANT_REFERENCE_TYPES = frozenset({"mention", "watching"})

# is_important() for a row of activity_feed read as `t`
INBOX_IMPORTANCE = (
    "t.reference_type IN ('mention', 'watching') AND t.activity_type != 'status.change'"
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


async def dispatch_inbox_messages(
    *,
    project_name: str,
    activity_id: str,
    activity_type: str,
    body: str,
    recipients: Mapping[str, str],
    origin: Mapping[str, object] | None = None,
    parents: Sequence[Mapping[str, object]] = (),
    user_name: str | None,
) -> None:
    """Tell the recipients about a new activity, one event per part of the inbox.

    `recipients` maps a user name to the reference type that brings the
    activity to them. A user has one reference per activity, so one event.
    """

    important: list[str] = []
    other: list[str] = []
    for name, reference_type in recipients.items():
        if is_important(activity_type, reference_type):
            important.append(name)
        else:
            other.append(name)

    for is_important_message, names in ((True, important), (False, other)):
        if not names:
            continue
        summary: dict[str, object] = {
            "activityId": activity_id,
            "activityType": activity_type,
            "isImportant": is_important_message,
        }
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

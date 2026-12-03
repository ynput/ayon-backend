import asyncio
from unittest.mock import AsyncMock, patch

from ayon_server.activities.inbox import (
    INBOX_IMPORTANCE,
    dispatch_inbox_messages,
    inbox_importance_condition,
    is_important,
)


def dispatch(
    activity_type: str = "comment",
    recipients: dict[str, str] | None = None,
    **kwargs,
) -> list[dict]:
    if recipients is None:
        recipients = {"alice": "mention", "bob": "relation", "carol": "watching"}
    mock = AsyncMock()
    with patch("ayon_server.events.eventstream.EventStream.dispatch", mock):
        asyncio.run(
            dispatch_inbox_messages(
                project_name="demo",
                activity_id="a" * 32,
                activity_type=activity_type,
                body="First line\nSecond line",
                recipients=recipients,
                user_name="dave",
                **kwargs,
            )
        )
    return [call.kwargs for call in mock.mock_calls]


def test_mentions_and_watched_entities_are_important():
    assert is_important("comment", "mention")
    assert is_important("comment", "watching")
    assert not is_important("comment", "relation")
    assert not is_important("status.change", "mention")


def test_one_event_per_part_of_the_inbox_and_one_per_user():
    events = dispatch()
    assert [(e["recipients"], e["summary"]["isImportant"]) for e in events] == [
        (["alice", "carol"], True),
        (["bob"], False),
    ]
    assert all(e["description"] == "First line" for e in events)
    assert all(e["store"] is False for e in events)


def test_a_status_change_is_never_important():
    events = dispatch("status.change", {"alice": "mention"})
    assert [(e["recipients"], e["summary"]["isImportant"]) for e in events] == [
        (["alice"], False)
    ]


def test_the_inbox_is_split_by_the_same_rule():
    assert inbox_importance_condition(important=True) == f"({INBOX_IMPORTANCE})"
    assert inbox_importance_condition(important=False) == f"NOT ({INBOX_IMPORTANCE})"


def test_the_event_says_where_it_happened():
    origin = {"type": "task", "id": "t" * 32, "name": "compositing"}
    parents = [{"type": "folder", "id": "f" * 32, "name": "sh010", "label": None}]
    (event,) = dispatch(recipients={"alice": "mention"}, origin=origin, parents=parents)
    assert event["summary"]["origin"] == origin
    assert event["summary"]["parents"] == parents

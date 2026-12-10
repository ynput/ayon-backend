import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from ayon_server.activities.inbox import (
    INBOX_IMPORTANCE,
    ActivityNotification,
    NotificationRoute,
    NotificationRouting,
    dispatch_inbox_messages,
    inbox_importance_condition,
    is_important,
    route_notification,
)
from ayon_server.activities.models import ActivityOrigin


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
    origin: ActivityOrigin = {"type": "task", "id": "t" * 32, "name": "compositing"}
    parents: list[ActivityOrigin] = [
        {"type": "folder", "id": "f" * 32, "name": "sh010", "label": None}
    ]
    (event,) = dispatch(recipients={"alice": "mention"}, origin=origin, parents=parents)
    assert event["summary"]["origin"] == origin
    assert event["summary"]["parents"] == parents


def test_the_inbox_reads_what_was_decided_for_a_message_first():
    assert "t.reference_data->>'important'" in INBOX_IMPORTANCE
    assert INBOX_IMPORTANCE.startswith("COALESCE(")


def test_routes_decide_the_part_and_the_system_notification():
    routes = {
        "alice": NotificationRoute(important=False, desktop=True),
        "bob": NotificationRoute(important=True, desktop=False),
        "carol": NotificationRoute(desktop=False),
    }
    events = dispatch(routes=routes)
    assert [
        (
            e["recipients"],
            e["summary"]["isImportant"],
            e["summary"].get("desktopEnabled"),
        )
        for e in events
    ] == [
        (["bob", "carol"], True, False),
        (["alice"], False, True),
    ]


class FakeConnection:
    def transaction(self):
        @asynccontextmanager
        async def savepoint():
            yield

        return savepoint()


@asynccontextmanager
async def fake_acquire(**_):
    yield FakeConnection()


NOTIFICATION = ActivityNotification(
    project_name="demo",
    activity_id="a" * 32,
    activity_type="comment",
    author="dave",
    recipients={"alice": "relation"},
    roles={"alice": "assignee"},
)


def test_without_an_addon_nothing_is_decided_and_nothing_is_queried():
    acquire = MagicMock()
    route = AsyncMock(return_value={"alice": NotificationRoute(important=True)})
    with (
        patch("ayon_server.lib.postgres.Postgres.acquire", acquire),
        patch.object(NotificationRouting, "route", route),
    ):
        assert asyncio.run(route_notification(NOTIFICATION)) == {}
    acquire.assert_not_called()
    route.assert_not_called()


def test_an_addon_decides_and_a_failing_one_falls_back_to_ayons_rule():
    route = {"alice": NotificationRoute(important=True)}
    with (
        patch("ayon_server.lib.postgres.Postgres.acquire", fake_acquire),
        patch.object(NotificationRouting, "enabled", True),
        patch.object(NotificationRouting, "route", AsyncMock(return_value=route)),
    ):
        assert asyncio.run(route_notification(NOTIFICATION)) == route
    failing = AsyncMock(side_effect=ValueError)
    with (
        patch("ayon_server.lib.postgres.Postgres.acquire", fake_acquire),
        patch.object(NotificationRouting, "enabled", True),
        patch.object(NotificationRouting, "route", failing),
    ):
        assert asyncio.run(route_notification(NOTIFICATION)) == {}
    failing.assert_awaited_once()

"""A login session survives an IP change inside an allowed IP range.

Session tests use public addresses: documentation ranges count as private,
and private addresses skip the IP check altogether.
"""

import pytest

from ayon_server.auth.session import Session
from ayon_server.config import ayonconfig
from ayon_server.utils.server import is_same_ip_range, parse_ip_ranges
from tests.unit.test_delegated_sessions import (  # noqa: F401
    events,
    fake_redis,
    make_request,
    make_user,
)


def test_parse_ip_ranges_skips_invalid_entries() -> None:
    ranges = parse_ip_ranges(" 198.51.100.0/24, nonsense,,2001:db8::/32 ")
    assert [str(r) for r in ranges] == ["198.51.100.0/24", "2001:db8::/32"]
    assert parse_ip_ranges(None) == []


@pytest.mark.parametrize(
    ("ip1", "ip2", "expected"),
    [
        ("198.51.100.1", "198.51.100.200", True),
        ("198.51.100.1", "198.51.101.1", False),  # second one outside
        ("203.0.113.1", "203.0.113.2", False),  # not in any range
        ("2001:db8::1", "2001:db8:ffff::1", True),
        ("198.51.100.1", "not-an-ip", False),
    ],
)
def test_is_same_ip_range(ip1: str, ip2: str, expected: bool) -> None:
    ranges = parse_ip_ranges("198.51.100.0/24,2001:db8::/32")
    assert is_same_ip_range(ip1, ip2, ranges) is expected


@pytest.mark.anyio
async def test_session_survives_ip_change_inside_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ayonconfig, "session_ip_allowed_ranges", "1.1.1.0/24")
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("1.1.1.20")) is not None


@pytest.mark.anyio
async def test_session_ends_when_ip_leaves_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ayonconfig, "session_ip_allowed_ranges", "1.1.1.0/24")
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("2.2.2.2")) is None


@pytest.mark.anyio
async def test_session_bound_to_ip_without_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ayonconfig, "session_ip_allowed_ranges", None)
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("1.1.1.20")) is None

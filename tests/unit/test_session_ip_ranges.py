"""A login session survives an IP change inside an allowed IP range.

Session tests use public addresses: documentation ranges count as private,
and private addresses skip the IP check altogether.
"""

from typing import Any

import pytest

from ayon_server.auth.session import Session
from ayon_server.config import ayonconfig
from ayon_server.config.serverconfig import AuthenticationModel
from ayon_server.utils import json_dumps
from ayon_server.utils.server import is_same_ip_range, parse_ip_ranges
from tests.unit.test_delegated_sessions import (  # noqa: F401
    events,
    fake_redis,
    make_request,
    make_user,
)


def set_server_config(store: dict[str, Any], **authentication: Any) -> None:
    store["server-config"] = json_dumps({"authentication": authentication})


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
    ranges = parse_ip_ranges(["198.51.100.0/24", "2001:db8::/32"])
    assert is_same_ip_range(ip1, ip2, ranges) is expected


def test_settings_defaults_come_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ayonconfig, "disable_check_session_ip", True)
    monkeypatch.setattr(
        ayonconfig, "session_ip_allowed_ranges", "1.1.1.0/24, 2001:db8::/32"
    )
    config = AuthenticationModel()
    assert config.check_session_ip is False
    assert config.session_ip_allowed_ranges == ["1.1.1.0/24", "2001:db8::/32"]


def test_settings_reject_an_invalid_range() -> None:
    with pytest.raises(ValueError, match="Invalid IP range"):
        AuthenticationModel(session_ip_allowed_ranges=["1.1.1.0/24", "nonsense"])


@pytest.mark.anyio
async def test_session_survives_ip_change_inside_range(
    fake_redis: dict[str, Any],  # noqa: F811
) -> None:
    set_server_config(fake_redis, session_ip_allowed_ranges=["1.1.1.0/24"])
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("1.1.1.20")) is not None


@pytest.mark.anyio
async def test_session_follows_ip_inside_range(
    fake_redis: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ayon_server.config import serverconfig

    set_server_config(fake_redis, session_ip_allowed_ranges=["1.1.1.0/24"])
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    checked = await Session.check(session.token, make_request("1.1.1.20"))
    assert checked is not None
    assert checked.client_info is not None
    assert checked.client_info.ip == "1.1.1.20"

    # Rebound: the next request from the new IP does not read the config
    async def fail() -> AuthenticationModel:
        raise AssertionError("config read")

    monkeypatch.setattr(serverconfig, "get_authentication_config", fail)
    assert await Session.check(session.token, make_request("1.1.1.20")) is not None


@pytest.mark.anyio
async def test_session_ends_when_ip_leaves_range(
    fake_redis: dict[str, Any],  # noqa: F811
) -> None:
    set_server_config(fake_redis, session_ip_allowed_ranges=["1.1.1.0/24"])
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("2.2.2.2")) is None


@pytest.mark.anyio
async def test_session_bound_to_ip_without_ranges() -> None:
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("1.1.1.20")) is None


@pytest.mark.anyio
async def test_environment_ranges_apply_without_server_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ayonconfig, "session_ip_allowed_ranges", "1.1.1.0/24")
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    assert await Session.check(session.token, make_request("1.1.1.20")) is not None


@pytest.mark.anyio
async def test_server_config_can_switch_the_check_off(
    fake_redis: dict[str, Any],  # noqa: F811
) -> None:
    set_server_config(fake_redis, check_session_ip=False)
    session = await Session.create(make_user(), make_request("1.1.1.10"))
    checked = await Session.check(session.token, make_request("2.2.2.2"))
    assert checked is not None
    # Rebound, so later requests from 2.2.2.2 skip the config read
    assert checked.client_info is not None
    assert checked.client_info.ip == "2.2.2.2"


@pytest.mark.anyio
async def test_config_is_not_read_when_ip_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ayon_server.config import serverconfig

    session = await Session.create(make_user(), make_request("1.1.1.10"))
    calls = 0
    original = serverconfig.get_authentication_config

    async def counting() -> AuthenticationModel:
        nonlocal calls
        calls += 1
        return await original()

    monkeypatch.setattr(serverconfig, "get_authentication_config", counting)
    assert await Session.check(session.token, make_request("1.1.1.10")) is not None
    assert calls == 0
    assert await Session.check(session.token, make_request("2.2.2.2")) is None
    assert calls == 1

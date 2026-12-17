"""The stored server URL is used; Ynput Cloud is asked at start or when none is set."""

from typing import Any

import pytest

from ayon_server.config.serverconfig import ServerConfigModel
from ayon_server.helpers import server_url
from ayon_server.helpers.cloud import CloudUtils, YnputCloudInfoModel


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch):
    """Patch the server config and Ynput Cloud, return written updates."""
    updates: list[dict[str, Any]] = []
    cloud_calls: list[bool] = []

    def _setup(stored: str, cloud: str | None, managed: bool) -> tuple[list, list]:
        async def get_server_config() -> ServerConfigModel:
            return ServerConfigModel(server_url=stored)  # type: ignore[call-arg]

        async def get_cloud_info() -> YnputCloudInfoModel:
            cloud_calls.append(True)
            return YnputCloudInfoModel(
                instance_id="test", server_url=cloud, managed=managed
            )  # type: ignore[call-arg]

        async def update_server_config(data: dict[str, Any]) -> None:
            updates.append(data)

        monkeypatch.setattr(server_url, "get_server_config", get_server_config)
        monkeypatch.setattr(server_url, "update_server_config", update_server_config)
        monkeypatch.setattr(CloudUtils, "get_cloud_info", get_cloud_info)
        return updates, cloud_calls

    return _setup


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored", "cloud", "managed", "expected", "written"),
    [
        # stored URL is used without asking Ynput Cloud
        ("https://old.test/", "https://new.test", True, "https://old.test", False),
        # nothing stored: Ynput Cloud's URL is used and stored if managed
        ("", "https://new.test/", True, "https://new.test", True),
        ("", "https://new.test", False, None, False),
        ("", None, True, None, False),
    ],
)
async def test_get_server_url(setup, stored, cloud, managed, expected, written) -> None:
    updates, cloud_calls = setup(stored, cloud, managed)
    assert await server_url.get_server_url() == expected
    assert updates == ([{"server_url": expected}] if written else [])
    assert bool(cloud_calls) == (not stored)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored", "cloud", "managed", "expected", "written"),
    [
        ("https://old.test", "https://new.test/", True, "https://new.test", True),
        ("https://new.test", "https://new.test/", True, "https://new.test", False),
        ("https://old.test", "https://new.test", False, None, False),
    ],
)
async def test_sync_server_url(
    setup, stored, cloud, managed, expected, written
) -> None:
    updates, _ = setup(stored, cloud, managed)
    assert await server_url.sync_server_url() == expected
    assert updates == ([{"server_url": expected}] if written else [])

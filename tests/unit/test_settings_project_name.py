from types import SimpleNamespace
from typing import Any

import pytest

from api.settings import settings
from ayon_server.exceptions import NotFoundException
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis


@pytest.fixture
def settings_store(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    loaded_projects: list[str | None] = []

    async def get_json(namespace: str, key: str) -> Any:
        if (namespace, key) == ("global", "project-list"):
            return [
                {
                    "name": "MyProject",
                    "code": "MP",
                    "created_at": "2026-12-10T00:00:00Z",
                    "nickname": "my-project",
                }
            ]
        return None

    async def get(*args: Any, **kwargs: Any) -> None:
        return None

    async def set_value(*args: Any, **kwargs: Any) -> None:
        pass

    async def fetch(query: str, *args: Any) -> list[dict[str, Any]]:
        assert "FROM bundles" in query
        return [{"name": "bundle", "addons": {}}]

    async def fetchrow(query: str, project_name: str) -> dict[str, Any] | None:
        assert "FROM projects WHERE name = $1" in query
        return {"bundle": {}} if project_name == "MyProject" else None

    async def load_all_settings(**kwargs: Any) -> dict[Any, Any]:
        loaded_projects.append(kwargs["project_name"])
        return {}

    monkeypatch.setattr(Redis, "get_json", get_json)
    monkeypatch.setattr(Redis, "get", get)
    monkeypatch.setattr(Redis, "set", set_value)
    monkeypatch.setattr(Postgres, "fetch", fetch)
    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)
    monkeypatch.setattr(settings, "load_all_settings", load_all_settings)
    return loaded_projects


async def request_settings(project_name: str | None, variant: str) -> Any:
    return await settings.get_all_settings(
        user=SimpleNamespace(name="user"),  # type: ignore[arg-type]
        site_id=None,
        bundle_name=None,
        project_name=project_name,
        project_bundle_name=None,
        variant=variant,
        summary=False,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("variant", ["production", "staging", "dev-bundle"])
@pytest.mark.parametrize("project_name", ["MyProject", "myproject"])
async def test_settings_resolve_canonical_project_for_every_variant(
    settings_store: list[str | None], project_name: str, variant: str
) -> None:
    result = await request_settings(project_name, variant)

    assert result.project_name == "MyProject"
    assert settings_store == ["MyProject"]


@pytest.mark.anyio
@pytest.mark.parametrize("variant", ["production", "staging", "dev-bundle"])
async def test_settings_reject_unknown_project_for_every_variant(
    settings_store: list[str | None], variant: str
) -> None:
    with pytest.raises(NotFoundException) as exc:
        await request_settings("missing", variant)

    assert exc.value.status == 404
    assert settings_store == []


@pytest.mark.anyio
async def test_studio_settings_need_no_project(
    settings_store: list[str | None],
) -> None:
    result = await request_settings(None, "production")

    assert result.project_name is None
    assert settings_store == [None]

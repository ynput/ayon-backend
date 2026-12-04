"""Addon settings overrides (/api/addons/{name}/{version}/overrides)."""

from typing import Any

import httpx
import pytest

from .conftest import TempProject


def find_studio_only_field(api: httpx.Client) -> tuple[str, str, str, str]:
    """Return an addon with a studio-only root field and a project field.

    Returns (addon_name, version, studio_only_key, project_key).
    """
    addons = api.get("/api/addons", params={"details": True}).json()["addons"]
    for addon in addons:
        for version, info in addon["versions"].items():
            if not info.get("hasSettings") or info.get("isBroken"):
                continue
            response = api.get(f"/api/addons/{addon['name']}/{version}/schema")
            if response.status_code != 200:
                continue
            schema = response.json()
            if schema.get("isgroup"):
                continue
            props: dict[str, Any] = schema.get("properties", {})
            studio_only = [k for k, p in props.items() if p.get("scope") == ["studio"]]
            # A leaf, so it is pinned whenever its own scope allows it
            in_project = [
                k
                for k, p in props.items()
                if "project" in p.get("scope", [])
                and not {"$ref", "allOf", "anyOf"} & p.keys()
                and p.get("type") != "object"
            ]
            if studio_only and in_project:
                return addon["name"], version, studio_only[0], in_project[0]
    pytest.skip("No addon with a studio-only settings field")


def test_project_pin_skips_studio_only_fields(
    api: httpx.Client, temp_project: TempProject
) -> None:
    addon_name, version, studio_key, project_key = find_studio_only_field(api)
    url = f"/api/addons/{addon_name}/{version}/overrides/{temp_project.name}"
    raw_url = f"/api/addons/{addon_name}/{version}/rawOverrides/{temp_project.name}"

    # Pinning the studio-only field itself stores nothing
    response = api.post(url, json={"action": "pin", "path": [studio_key]})
    assert response.status_code == 204, response.text
    assert studio_key not in api.get(raw_url).json()

    # Pinning the whole addon stores the project fields only
    response = api.post(url, json={"action": "pin", "path": []})
    assert response.status_code == 204, response.text
    overrides = api.get(raw_url).json()
    assert project_key in overrides
    assert studio_key not in overrides

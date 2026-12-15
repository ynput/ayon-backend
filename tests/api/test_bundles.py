"""Bundles REST endpoints.

The tests create their own (non-production, non-staging) bundles
and delete them afterwards, so the bundles of the server are not affected.
"""

import time
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest


def get_bundle(api: httpx.Client, name: str) -> dict[str, Any]:
    response = api.get("/api/bundles", params={"archived": True})
    assert response.status_code == 200, response.text
    for bundle in response.json()["bundles"]:
        if bundle["name"] == name:
            return bundle
    raise AssertionError(f"Bundle {name} not found")


def patch_bundle(api: httpx.Client, name: str, data: dict[str, Any]) -> None:
    response = api.patch(f"/api/bundles/{name}", json=data, params={"force": True})
    assert response.status_code == 204, response.text


@pytest.fixture
def bundle_name(api: httpx.Client) -> Iterator[str]:
    """Name of a bundle to create (deleted afterwards)."""
    name = f"apitest_{uuid.uuid4().hex[:8]}"
    yield name
    api.delete(f"/api/bundles/{name}")


def create_bundle(api: httpx.Client, name: str, **data: Any) -> dict[str, Any]:
    response = api.post(
        "/api/bundles",
        json={"name": name, "addons": {}, **data},
        params={"force": True},
    )
    assert response.status_code == 201, response.text
    return get_bundle(api, name)


def test_create_shape(api: httpx.Client, bundle_name: str):
    bundle = create_bundle(api, bundle_name)
    assert bundle["description"] is None
    assert bundle["isProject"] is False
    assert bundle["dependencyPackages"] == {}
    assert bundle["updatedAt"]
    assert bundle["createdAt"]


def test_create_with_data(api: httpx.Client, bundle_name: str):
    bundle = create_bundle(
        api,
        bundle_name,
        description="Created by API tests",
        dependencyPackages={"windows": "nonexistent.zip"},
    )
    assert bundle["description"] == "Created by API tests"
    assert bundle["dependencyPackages"] == {"windows": "nonexistent.zip"}


def test_create_invalid_platform(api: httpx.Client, bundle_name: str):
    response = api.post(
        "/api/bundles",
        json={"name": bundle_name, "dependencyPackages": {"amiga": "a.zip"}},
        params={"force": True},
    )
    assert response.status_code == 400, response.text


def test_patch_description(api: httpx.Client, bundle_name: str):
    created = create_bundle(api, bundle_name, description="Original")

    # Patching other fields keeps the description
    patch_bundle(api, bundle_name, {"isArchived": True})
    bundle = get_bundle(api, bundle_name)
    assert bundle["isArchived"] is True
    assert bundle["description"] == "Original"

    patch_bundle(api, bundle_name, {"description": "Changed"})
    assert get_bundle(api, bundle_name)["description"] == "Changed"

    # Explicit null clears it
    patch_bundle(api, bundle_name, {"description": None})
    bundle = get_bundle(api, bundle_name)
    assert bundle["description"] is None
    assert bundle["createdAt"] == created["createdAt"]


def test_patch_updates_timestamp(api: httpx.Client, bundle_name: str):
    created = create_bundle(api, bundle_name)
    time.sleep(0.01)
    patch_bundle(api, bundle_name, {"description": "Changed"})
    bundle = get_bundle(api, bundle_name)
    updated_at = datetime.fromisoformat(bundle["updatedAt"])
    assert updated_at > datetime.fromisoformat(created["updatedAt"])
    assert bundle["createdAt"] == created["createdAt"]


def test_force_allows_client_addon_changes(api: httpx.Client, bundle_name: str):
    response = api.get("/api/bundles")
    assert response.status_code == 200, response.text
    core_version = next(
        (
            bundle["addons"]["core"]
            for bundle in response.json()["bundles"]
            if bundle.get("addons", {}).get("core")
        ),
        None,
    )
    if core_version is None:
        pytest.skip("An installed core addon is required")
    created = create_bundle(api, bundle_name, addons={"core": core_version})
    assert not created["isDev"]

    removal = {"addons": {"core": None}}
    response = api.patch(f"/api/bundles/{bundle_name}", json=removal)
    assert response.status_code == 400, response.text
    assert "cannot be patched on a non-dev bundle" in response.text
    assert get_bundle(api, bundle_name)["addons"]["core"] == core_version

    patch_bundle(api, bundle_name, removal)
    assert "core" not in get_bundle(api, bundle_name)["addons"]

    patch_bundle(api, bundle_name, {"addons": {"core": core_version}})
    assert get_bundle(api, bundle_name)["addons"]["core"] == core_version


def test_settings_missing_project_bundle_message(api: httpx.Client, bundle_name: str):
    create_bundle(api, bundle_name)
    project_bundle = f"__project__{bundle_name}__production"
    response = api.get(
        "/api/settings",
        params={
            "bundle_name": bundle_name,
            "project_bundle_name": project_bundle,
            "variant": "staging",
            "summary": True,
        },
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == (
        f"Project bundle {project_bundle} not found"
        " or not assigned to a project for staging"
    )

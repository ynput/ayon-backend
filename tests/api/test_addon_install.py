"""Addon upload (/api/addons/install)."""

import io
import uuid
import zipfile

import httpx
import pytest


def addon_zip(name: str, server_requirement: str) -> bytes:
    package_py = (
        f"name = {name!r}\n"
        "version = '1.0.0'\n"
        f"ayon_server_version = {server_requirement!r}\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("package.py", package_py)
        zf.writestr("server/__init__.py", "")
    return buffer.getvalue()


def test_upload_rejects_addon_requiring_newer_server(api: httpx.Client) -> None:
    """An addon requiring a newer AYON server is rejected on upload."""
    name = f"apitest_{uuid.uuid4().hex[:8]}"
    response = api.post(
        "/api/addons/install",
        content=addon_zip(name, ">=999.0.0"),
        headers={"content-type": "application/octet-stream"},
    )
    if response.status_code == 403:
        pytest.skip(f"Addon uploads are not allowed: {response.text}")
    if response.status_code != 409:
        # Accepted: the addon gets installed, remove it again
        api.delete(f"/api/addons/{name}")
    assert response.status_code == 409, response.text
    assert ">=999.0.0" in response.json()["detail"]

import uuid

import httpx

from .conftest import TempProject


def test_project_code_is_not_unique(api: httpx.Client, temp_project: TempProject):
    code = api.get(f"/api/projects/{temp_project.name}").json()["code"]
    name = f"apitest_{uuid.uuid4().hex[:8]}"
    response = api.post("/api/projects", json={"name": name, "code": code.upper()})
    try:
        assert response.status_code == 201, response.text
        assert api.get(f"/api/projects/{name}").json()["code"] == code.upper()
    finally:
        api.delete(f"/api/projects/{name}")

"""Project-manager permissions, grant administration, and entity access."""

import base64
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from .conftest import TempProject, create_temp_project


@dataclass
class ProjectManagerAccess:
    """A regular user managing project A, with restricted access to project B."""

    api: httpx.Client
    user: httpx.Client
    project_a: TempProject
    project_b: TempProject
    group: str

    def permissions(self, project: TempProject) -> dict[str, Any]:
        response = self.user.get(f"/api/users/me/permissions/{project.name}")
        assert response.status_code == 200, response.text
        return response.json()

    def set_manage(self, manage: bool) -> None:
        """Update project A's override and wait for access-group propagation."""
        response = self.api.put(
            f"/api/accessGroups/{self.group}/{self.project_a.name}",
            json={
                "project": {"manage": manage},
                "read": {"enabled": True, "access_list": []},
            },
        )
        assert response.status_code == 204, response.text

        deadline = time.monotonic() + 10
        while True:
            permissions = self.permissions(self.project_a)
            if permissions["project"]["manage"] is manage:
                return
            assert time.monotonic() < deadline, permissions
            time.sleep(0.1)


@pytest.fixture
def project_manager_access(
    api: httpx.Client, other_user: httpx.Client
) -> Iterator[ProjectManagerAccess]:
    """Create isolated project permissions without making the user a global manager."""
    response = other_user.get("/api/users/me")
    assert response.status_code == 200, response.text
    user_name = response.json()["name"]
    group = f"apitest_{uuid.uuid4().hex[:8]}"
    group_url = f"/api/accessGroups/{group}/_"
    with create_temp_project(api) as project_a, create_temp_project(api) as project_b:
        try:
            response = api.put(
                group_url,
                json={
                    "project": {"manage": False},
                    "read": {"enabled": True, "access_list": []},
                },
            )
            assert response.status_code == 204, response.text
            response = api.patch(
                f"/api/users/{user_name}/accessGroups",
                json={
                    "accessGroups": [
                        {"project": project.name, "accessGroups": [group]}
                        for project in (project_a, project_b)
                    ]
                },
            )
            assert response.status_code == 204, response.text
            access = ProjectManagerAccess(api, other_user, project_a, project_b, group)
            access.set_manage(True)
            yield access
        finally:
            response = api.patch(
                f"/api/users/{user_name}/accessGroups",
                json={
                    "accessGroups": [
                        {"project": project.name, "accessGroups": []}
                        for project in (project_a, project_b)
                    ]
                },
            )
            assert response.status_code == 204, response.text
            response = api.delete(group_url)
            assert response.status_code == 204, response.text


def test_project_manager_permissions(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access

    project_a = access.permissions(access.project_a)
    assert project_a["project"] == {
        "manage": True,
        "anatomy": 2,
        "access": 0,
        "settings": 2,
        "force_delete": True,
    }
    project_b = access.permissions(access.project_b)
    assert project_b["project"]["manage"] is False
    assert project_b["read"]["enabled"] is True
    assert project_b["read"]["access_list"] == []

    response = access.user.get("/api/users/me/permissions")
    assert response.status_code == 200, response.text
    permissions = response.json()
    assert permissions["user_level"] == "user"
    assert (
        permissions["projects"][access.project_a.name]["project"]
        == project_a["project"]
    )
    assert permissions["projects"][access.project_b.name]["project"]["manage"] is False
    assert permissions["studio"]["create_projects"] is False
    assert permissions["studio"]["list_all_users"] is False


def test_project_manager_keeps_global_user_identity(
    project_manager_access: ProjectManagerAccess,
) -> None:
    response = project_manager_access.user.post(
        "/graphql", json={"query": "{ me { isManager isAdmin isService } }"}
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result.get("errors"), result
    assert result["data"]["me"] == {
        "isManager": False,
        "isAdmin": False,
        "isService": False,
    }


def test_recreated_global_group_does_not_restore_deleted_override(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    response = access.user.get("/api/users/me")
    assert response.status_code == 200, response.text
    user_name = response.json()["name"]
    group_url = f"/api/accessGroups/{access.group}/_"
    assert access.permissions(access.project_a)["project"]["manage"] is True

    response = access.api.delete(group_url)
    assert response.status_code == 204, response.text
    try:
        deadline = time.monotonic() + 10
        while True:
            response = access.api.get(f"/api/users/{user_name}")
            assert response.status_code == 200, response.text
            groups = response.json()["data"].get("accessGroups", {})
            if all(access.group not in names for names in groups.values()):
                break
            assert time.monotonic() < deadline, groups
            time.sleep(0.1)
    finally:
        response = access.api.put(group_url, json={"project": {"manage": False}})
        assert response.status_code == 204, response.text

    response = access.api.patch(
        f"/api/users/{user_name}/accessGroups",
        json={
            "accessGroups": [
                {"project": project.name, "accessGroups": [access.group]}
                for project in (access.project_a, access.project_b)
            ]
        },
    )
    assert response.status_code == 204, response.text
    deadline = time.monotonic() + 10
    while access.permissions(access.project_a)["project"]["manage"]:
        assert time.monotonic() < deadline
        time.sleep(0.1)


def test_project_rename_preserves_management_override(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    response = access.api.put(
        f"/api/accessGroups/{access.group}/_", json={"project": {"manage": True}}
    )
    assert response.status_code == 204, response.text
    deadline = time.monotonic() + 10
    while not access.permissions(access.project_b)["project"]["manage"]:
        assert time.monotonic() < deadline
        time.sleep(0.1)
    access.set_manage(False)

    old_name = access.project_a.name
    new_name = f"{old_name}_renamed"
    response = access.api.post(
        f"/api/projects/{old_name}/rename", json={"name": new_name}
    )
    assert response.status_code == 204, response.text
    try:
        deadline = time.monotonic() + 10
        while True:
            response = access.user.get(f"/api/users/me/permissions/{new_name}")
            assert response.status_code == 200, response.text
            if not response.json()["project"]["manage"]:
                break
            assert time.monotonic() < deadline, response.text
            time.sleep(0.1)
    finally:
        response = access.api.post(
            f"/api/projects/{new_name}/rename", json={"name": old_name}
        )
        assert response.status_code == 204, response.text


def test_project_management_grant_and_revoke(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    folder_ids = {
        project.name: project.create(
            "folder", name="restricted", folder_type=project.folder_types[0]
        )
        for project in (access.project_a, access.project_b)
    }
    for manage in (False, True, False):
        access.set_manage(manage)

        project_a_permissions = access.permissions(access.project_a)["project"]
        assert project_a_permissions["manage"] is manage
        assert project_a_permissions["anatomy"] == (2 if manage else 0)
        assert project_a_permissions["settings"] == (2 if manage else 0)
        assert project_a_permissions["force_delete"] is manage
        assert project_a_permissions["access"] == 0
        assert access.permissions(access.project_b)["project"]["manage"] is False
        for project in (access.project_a, access.project_b):
            allowed = manage and project is access.project_a
            response = access.user.get(
                f"/api/projects/{project.name}/folders/{folder_ids[project.name]}"
            )
            assert response.status_code == (200 if allowed else 403), response.text
            response = access.user.patch(
                f"/api/projects/{project.name}", json={"label": "Managed"}
            )
            assert response.status_code == (204 if allowed else 403), response.text


@pytest.fixture
def project_access_admin(
    project_manager_access: ProjectManagerAccess,
) -> ProjectManagerAccess:
    access = project_manager_access
    response = access.api.put(
        f"/api/accessGroups/{access.group}/{access.project_a.name}",
        json={"project": {"manage": True, "access": 2}},
    )
    assert response.status_code == 204, response.text
    deadline = time.monotonic() + 10
    while True:
        permissions = access.permissions(access.project_a)
        if permissions["project"]["access"] == 2:
            return access
        assert time.monotonic() < deadline, permissions
        time.sleep(0.1)


@pytest.mark.parametrize("change", ["grant", "revoke", "inherit", "ordinary"])
def test_delegated_group_changes(
    project_access_admin: ProjectManagerAccess, change: str
) -> None:
    access = project_access_admin
    group = f"apitest_{uuid.uuid4().hex[:8]}"
    global_url = f"/api/accessGroups/{group}/_"
    project_url = f"/api/accessGroups/{group}/{access.project_a.name}"
    before = change == "revoke"
    response = access.api.put(
        global_url, json={"project": {"manage": change == "inherit"}}
    )
    assert response.status_code == 204, response.text
    try:
        response = access.api.put(project_url, json={"project": {"manage": before}})
        assert response.status_code == 204, response.text

        if change == "inherit":
            response = access.user.delete(project_url)
        else:
            response = access.user.put(
                project_url,
                json={"project": {"manage": change == "grant", "anatomy": 2}},
            )
        expected = 204 if change == "ordinary" else 403
        assert response.status_code == expected, response.text
        response = access.api.get(project_url)
        assert response.status_code == 200, response.text
        assert response.json()["project"]["manage"] is before
        if change == "ordinary":
            assert response.json()["project"]["anatomy"] == 2
    finally:
        response = access.api.delete(project_url)
        assert response.status_code == 204, response.text
        response = access.api.delete(global_url)
        assert response.status_code == 204, response.text


def test_delegated_group_cannot_pin_inherited_management(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    global_url = f"/api/accessGroups/{access.group}/_"
    project_url = f"/api/accessGroups/{access.group}/{access.project_a.name}"
    response = access.api.put(
        global_url, json={"project": {"manage": True, "access": 2}}
    )
    assert response.status_code == 204, response.text
    response = access.api.delete(project_url)
    assert response.status_code == 204, response.text

    deadline = time.monotonic() + 10
    while True:
        project = access.permissions(access.project_a)["project"]
        if project["manage"] and project["access"] == 2:
            break
        assert time.monotonic() < deadline, project
        time.sleep(0.1)

    response = access.user.put(
        project_url, json={"project": {"manage": True, "access": 2}}
    )
    assert response.status_code == 403, response.text

    response = access.api.put(global_url, json={"project": {"manage": False}})
    assert response.status_code == 204, response.text
    deadline = time.monotonic() + 10
    while access.permissions(access.project_a)["project"]["manage"]:
        assert time.monotonic() < deadline
        time.sleep(0.1)


@pytest.mark.parametrize("bulk", [False, True])
def test_delegated_membership_cannot_revoke_management(
    project_access_admin: ProjectManagerAccess, bulk: bool
) -> None:
    access = project_access_admin
    response = access.user.get("/api/users/me")
    assert response.status_code == 200, response.text
    user_name = response.json()["name"]
    if bulk:
        response = access.user.post(
            "/api/access", json={user_name: {access.project_a.name: []}}
        )
    else:
        response = access.user.patch(
            f"/api/projects/{access.project_a.name}/users/{user_name}", json=[]
        )
    assert response.status_code == 403, response.text
    assert access.permissions(access.project_a)["project"]["manage"] is True


@pytest.mark.parametrize("bulk", [False, True])
def test_skeleton_membership_uses_inherited_management_grants(
    api: httpx.Client, other_user: httpx.Client, bulk: bool
) -> None:
    suffix = uuid.uuid4().hex[:8]
    project = f"apitest_{suffix}"
    delegate = f"delegate_{suffix}"
    artist = f"artist_{suffix}"
    lead = f"lead_{suffix}"
    response = other_user.get("/api/users/me")
    assert response.status_code == 200, response.text
    user_name = response.json()["name"]
    groups_created = []
    project_created = False

    try:
        for group, permissions in (
            (delegate, {"access": 2}),
            (artist, {}),
            (lead, {"manage": True}),
        ):
            response = api.put(
                f"/api/accessGroups/{group}/_",
                json={"project": permissions},
            )
            assert response.status_code == 204, response.text
            groups_created.append(group)
        response = api.post(
            "/api/projects",
            json={"name": project, "code": suffix, "skeleton": True},
        )
        assert response.status_code == 201, response.text
        project_created = True
        response = api.patch(
            f"/api/users/{user_name}/accessGroups",
            json={
                "accessGroups": [
                    {"project": project, "accessGroups": [delegate, artist]}
                ]
            },
        )
        assert response.status_code == 204, response.text
        deadline = time.monotonic() + 10
        while True:
            response = other_user.get("/api/users/me/permissions")
            assert response.status_code == 200, response.text
            project_permissions = response.json()["projects"].get(project, {})
            if project_permissions.get("project", {}).get("access") == 2:
                break
            assert time.monotonic() < deadline, response.text
            time.sleep(0.1)

        def update(groups: list[str]) -> httpx.Response:
            if bulk:
                return other_user.post(
                    "/api/access", json={user_name: {project: groups}}
                )
            return other_user.patch(
                f"/api/projects/{project}/users/{user_name}", json=groups
            )

        response = update([delegate])
        assert response.status_code == (204 if bulk else 200), response.text
        response = update([delegate, lead])
        assert response.status_code == 403, response.text
        response = api.get(f"/api/users/{user_name}")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["accessGroups"][project] == [delegate]
    finally:
        if project_created:
            response = api.patch(
                f"/api/users/{user_name}/accessGroups",
                json={"accessGroups": [{"project": project, "accessGroups": []}]},
            )
            assert response.status_code == 204, response.text
            response = api.delete(f"/api/projects/{project}")
            assert response.status_code == 204, response.text
        for group in groups_created:
            response = api.delete(f"/api/accessGroups/{group}/_")
            assert response.status_code == 204, response.text


@pytest.fixture
def entity_manager_access(
    project_manager_access: ProjectManagerAccess,
) -> ProjectManagerAccess:
    access = project_manager_access
    for project, manage in ((access.project_a, True), (access.project_b, False)):
        response = access.api.put(
            f"/api/accessGroups/{access.group}/{project.name}",
            json={
                "project": {"manage": manage},
                **{
                    key: {"enabled": True, "access_list": []}
                    for key in ("read", "create", "update", "publish")
                },
            },
        )
        assert response.status_code == 204, response.text
        deadline = time.monotonic() + 10
        while True:
            permissions = access.permissions(project)
            if permissions["project"]["manage"] is manage and all(
                permissions[key]["enabled"] and not permissions[key]["access_list"]
                for key in ("read", "create", "update", "publish")
            ):
                break
            assert time.monotonic() < deadline, permissions
            time.sleep(0.1)
    return access


@pytest.mark.parametrize(
    "entity_type",
    ["folder", "task", "product", "version", "representation", "workfile"],
)
@pytest.mark.parametrize("bulk", [False, True])
def test_scoped_entity_create_and_update(
    entity_manager_access: ProjectManagerAccess, entity_type: str, bulk: bool
) -> None:
    access = entity_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        folder_id = project.create(
            "folder", name="parent", folder_type=project.folder_types[0]
        )
        task_id = project.create(
            "task",
            name="animation",
            task_type=project.task_types[0],
            folder_id=folder_id,
        )
        product_id = project.create(
            "product", name="renderMain", product_type="render", folder_id=folder_id
        )
        version_id = project.create("version", version=1, product_id=product_id)
        payload = {
            "folder": {
                "name": "child",
                "folder_type": project.folder_types[0],
                "parent_id": folder_id,
            },
            "task": {
                "name": "lighting",
                "task_type": project.task_types[0],
                "folder_id": folder_id,
            },
            "product": {
                "name": "renderOther",
                "product_type": "render",
                "folder_id": folder_id,
            },
            "version": {"version": 2, "product_id": product_id},
            "representation": {"name": "exr", "version_id": version_id},
            "workfile": {"path": "work/scene.ma", "task_id": task_id},
        }[entity_type]
        existing_payload = dict(payload)
        if "name" in existing_payload:
            existing_payload["name"] = f"existing_{existing_payload['name']}"
        elif entity_type == "version":
            existing_payload["version"] = 3
        else:
            existing_payload["path"] = "work/existing.ma"
        entity_id = project.create(entity_type, **existing_payload)
        base_url = f"/api/projects/{project.name}"
        create_id = uuid.uuid4().hex

        for action, target_id, data in (
            ("create", create_id, {**payload, "id": create_id}),
            ("update", entity_id, {"data": {"scopedManagementTest": True}}),
        ):
            if bulk:
                response = access.user.post(
                    f"{base_url}/operations",
                    json={
                        "operations": [
                            {
                                "type": action,
                                "entityType": entity_type,
                                "entityId": target_id,
                                "data": data,
                            }
                        ]
                    },
                )
                assert response.status_code == 200, response.text
                result = response.json()["operations"][0]
                assert result["success"] is allowed, result
                status = result["status"]
            else:
                url = f"{base_url}/{entity_type}s"
                if action == "create":
                    response = access.user.post(url, json=data)
                else:
                    response = access.user.patch(f"{url}/{target_id}", json=data)
                status = response.status_code
            expected = (201 if action == "create" else 204) if allowed else 403
            assert status == expected, response.text

        assert project.exists(entity_type, create_id) is allowed
        stored = project.get(entity_type, entity_id)
        assert stored["data"].get("scopedManagementTest", False) is allowed


@pytest.mark.parametrize("bulk", [False, True])
def test_scoped_force_delete(
    project_manager_access: ProjectManagerAccess, bulk: bool
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        folder_id = project.create(
            "folder", name="published", folder_type=project.folder_types[0]
        )
        product_id = project.create(
            "product", name="renderMain", product_type="render", folder_id=folder_id
        )
        version_id = project.create("version", version=1, product_id=product_id)
        assert access.permissions(project)["project"]["force_delete"] is allowed

        if bulk:
            response = access.user.post(
                f"/api/projects/{project.name}/operations",
                json={
                    "operations": [
                        {
                            "type": "delete",
                            "entityType": "folder",
                            "entityId": folder_id,
                            "force": True,
                        }
                    ]
                },
            )
            assert response.status_code == 200, response.text
            result = response.json()["operations"][0]
            assert result["success"] is allowed, result
            status = result["status"]
        else:
            response = access.user.delete(
                f"/api/projects/{project.name}/folders/{folder_id}",
                params={"force": "true"},
            )
            status = response.status_code

        assert status == (204 if allowed else 403), response.text
        for entity_type, entity_id in (
            ("folder", folder_id),
            ("product", product_id),
            ("version", version_id),
        ):
            assert project.exists(entity_type, entity_id) is not allowed


@pytest.mark.parametrize("force", [False, True])
def test_scoped_force_update(
    project_manager_access: ProjectManagerAccess, force: bool
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        folder_id = project.create(
            "folder", name="published", folder_type=project.folder_types[0]
        )
        product_id = project.create(
            "product", name="renderMain", product_type="render", folder_id=folder_id
        )
        project.create("version", version=1, product_id=product_id)
        allowed = project is access.project_a and force

        response = access.user.post(
            f"/api/projects/{project.name}/operations",
            json={
                "operations": [
                    {
                        "type": "update",
                        "entityType": "folder",
                        "entityId": folder_id,
                        "data": {"name": "renamed"},
                        "force": force,
                    }
                ]
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()["operations"][0]
        assert result["success"] is allowed, result
        assert result["status"] == (204 if allowed else 403), result
        assert project.get("folder", folder_id)["name"] == (
            "renamed" if allowed else "published"
        )


def test_scoped_project_metadata(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        url = f"/api/projects/{project.name}"
        response = access.user.patch(url, json={"label": "Managed project"})
        assert response.status_code == (204 if allowed else 403), response.text
        stored = access.api.get(url)
        assert stored.status_code == 200, stored.text
        assert (stored.json().get("label") == "Managed project") is allowed

    url = f"/api/projects/{access.project_a.name}"
    before = access.api.get(url).json()
    for payload in (
        {"active": False},
        {"config": {}},
        {"data": {"teams": []}},
        {"library": True},
        {"code": "NEW"},
        {"label": "Rejected", "active": True},
    ):
        response = access.user.patch(url, json=payload)
        assert response.status_code == 403, response.text
    after = access.api.get(url).json()
    assert after == before


def test_scoped_team_management(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    response = access.user.get("/api/users/me")
    assert response.status_code == 200, response.text
    name = response.json()["name"]
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        url = f"/api/projects/{project.name}/teams"
        response = access.user.put(f"{url}/lighting", json={"members": []})
        assert response.status_code == (204 if allowed else 403), response.text
        if not allowed:
            continue
        response = access.user.put(
            f"{url}/lighting/members/{name}", json={"name": name, "leader": True}
        )
        assert response.status_code == 204, response.text
        response = access.user.get(url, params={"show_members": "true"})
        assert response.status_code == 200, response.text
        assert response.json()[0]["members"][0]["name"] == name
        response = access.user.delete(f"{url}/lighting/members/{name}")
        assert response.status_code == 204, response.text
        response = access.user.patch(
            url, json=[{"name": "lighting", "members": [{"name": name}]}]
        )
        assert response.status_code == 204, response.text
        response = access.user.delete(f"{url}/lighting")
        assert response.status_code == 204, response.text


@pytest.mark.parametrize("action", ["overwrite", "delete"])
def test_scoped_file_ownership_bypass(
    project_manager_access: ProjectManagerAccess, action: str
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        url = f"/api/projects/{project.name}/files"
        headers = {"Content-Type": "text/plain", "X-File-Name": "example.txt"}
        response = access.api.post(url, content=b"original", headers=headers)
        assert response.status_code == 201, response.text
        file_id = response.json()["id"]
        if action == "overwrite":
            response = access.user.post(
                url, content=b"updated", headers={**headers, "X-File-Id": file_id}
            )
            assert response.status_code == (201 if allowed else 403), response.text
            stored = access.api.get(f"{url}/{file_id}", follow_redirects=True)
            assert stored.status_code == 200, stored.text
            assert stored.content == (b"updated" if allowed else b"original")
        else:
            response = access.user.delete(f"{url}/{file_id}")
            assert response.status_code == (204 if allowed else 403), response.text
            stored = access.api.get(f"{url}/{file_id}", follow_redirects=True)
            assert stored.status_code == (404 if allowed else 200), stored.text


def test_scoped_arbitrary_thumbnails(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "YAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        url = f"/api/projects/{project.name}/thumbnails/{uuid.uuid4().hex}"
        response = access.api.put(
            url, content=image, headers={"Content-Type": "image/png"}
        )
        assert response.status_code == 200, response.text
        response = access.user.get(url)
        assert response.status_code == (200 if allowed else 403), response.text
        response = access.user.put(
            url, content=image, headers={"Content-Type": "image/png"}
        )
        assert response.status_code == (200 if allowed else 403), response.text


@pytest.mark.parametrize("bulk", [False, True])
def test_scoped_link_creation(
    project_manager_access: ProjectManagerAccess, bulk: bool
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        response = access.api.put(
            f"/api/accessGroups/{access.group}/{project.name}",
            json={
                "project": {"manage": allowed},
                "links": {"enabled": True, "link_types": []},
            },
        )
        assert response.status_code == 204, response.text
        deadline = time.monotonic() + 10
        while True:
            permissions = access.permissions(project)
            if (
                permissions["links"]["enabled"]
                and not permissions["links"]["link_types"]
            ):
                break
            assert time.monotonic() < deadline, permissions
            time.sleep(0.1)
        input_id = project.create(
            "folder", name="input", folder_type=project.folder_types[0]
        )
        output_id = project.create(
            "folder", name="output", folder_type=project.folder_types[0]
        )
        link_type = "apitest|folder|folder"
        response = access.api.put(
            f"/api/projects/{project.name}/links/types/{link_type}", json={"data": {}}
        )
        assert response.status_code == 204, response.text
        payload = {"input": input_id, "output": output_id, "linkType": link_type}
        url = f"/api/projects/{project.name}/links"
        response = access.user.post(
            f"{url}/bulk" if bulk else url,
            json={"links": [payload]} if bulk else payload,
        )
        assert response.status_code == (200 if allowed else 403), response.text
        if allowed:
            link_id = (
                response.json()["created"][0]["id"] if bulk else response.json()["id"]
            )
            response = access.user.delete(f"{url}/{link_id}")
            assert response.status_code == 204, response.text


@pytest.mark.parametrize("action", ["update", "delete"])
def test_scoped_list_folder_ownership(
    project_manager_access: ProjectManagerAccess, action: str
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        url = f"/api/projects/{project.name}/entityListFolders"
        response = access.api.post(url, json={"label": "Other user's folder"})
        assert response.status_code == 200, response.text
        folder_id = response.json()["id"]
        if action == "update":
            response = access.user.patch(
                f"{url}/{folder_id}", json={"label": "Updated"}
            )
        else:
            response = access.user.delete(f"{url}/{folder_id}")
        assert response.status_code == (204 if allowed else 403), response.text
        stored = access.api.get(url)
        assert stored.status_code == 200, stored.text
        folder = next(
            (item for item in stored.json()["folders"] if item["id"] == folder_id),
            None,
        )
        if allowed and action == "delete":
            assert folder is None
        else:
            assert folder is not None
            assert folder["label"] == ("Updated" if allowed else "Other user's folder")


def test_scoped_activity_creation(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    for project in (access.project_a, access.project_b):
        allowed = project is access.project_a
        response = access.api.put(
            f"/api/accessGroups/{access.group}/{project.name}",
            json={
                "project": {"manage": allowed},
                "activities": {"enabled": True, "activities": []},
            },
        )
        assert response.status_code == 204, response.text
        deadline = time.monotonic() + 10
        while True:
            permissions = access.permissions(project)
            if (
                permissions["activities"]["enabled"]
                and not permissions["activities"]["activities"]
            ):
                break
            assert time.monotonic() < deadline, permissions
            time.sleep(0.1)
        folder_id = project.create(
            "folder", name="comments", folder_type=project.folder_types[0]
        )
        response = access.user.post(
            f"/api/projects/{project.name}/folder/{folder_id}/activities",
            json={"activityType": "comment", "body": "Scoped manager comment"},
        )
        assert response.status_code == (201 if allowed else 403), response.text


@pytest.mark.parametrize("entity_type", ["task", "product", "version"])
def test_scoped_graphql_and_rest_visibility(
    project_manager_access: ProjectManagerAccess, entity_type: str
) -> None:
    access = project_manager_access
    ids = {}
    for alias, project in (
        ("managed", access.project_a),
        ("restricted", access.project_b),
    ):
        manage = alias == "managed"
        response = access.api.put(
            f"/api/accessGroups/{access.group}/{project.name}",
            json={
                "project": {"manage": manage},
                "read": {
                    "enabled": True,
                    "access_list": [{"access_type": "hierarchy", "path": "/allowed"}],
                },
                "advanced": {"show_sibling_tasks": False},
            },
        )
        assert response.status_code == 204, response.text
        deadline = time.monotonic() + 10
        while True:
            permissions = access.permissions(project)
            if (
                permissions["read"]["access_list"]
                and not permissions["advanced"]["show_sibling_tasks"]
            ):
                break
            assert time.monotonic() < deadline, permissions
            time.sleep(0.1)
        folder_id = project.create(
            "folder", name="restricted", folder_type=project.folder_types[0]
        )
        task_id = project.create(
            "task",
            name="animation",
            folder_id=folder_id,
            task_type=project.task_types[0],
        )
        product_id = project.create(
            "product", name="renderMain", product_type="render", folder_id=folder_id
        )
        version_id = project.create("version", version=1, product_id=product_id)
        ids[alias] = {"task": task_id, "product": product_id, "version": version_id}[
            entity_type
        ]
        response = access.user.get(
            f"/api/projects/{project.name}/{entity_type}s/{ids[alias]}"
        )
        assert response.status_code == (200 if manage else 403), response.text

    query = (
        "{"
        + " ".join(
            f'{alias}: project(name: "{project.name}") {{ '
            f'{entity_type}s(ids: ["{ids[alias]}"]) {{ edges {{ node {{ id }} }} }} }}'
            for alias, project in (
                ("managed", access.project_a),
                ("restricted", access.project_b),
            )
        )
        + "}"
    )
    response = access.user.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result.get("errors"), result
    assert result["data"]["managed"][f"{entity_type}s"]["edges"] == [
        {"node": {"id": ids["managed"]}}
    ]
    assert result["data"]["restricted"][f"{entity_type}s"]["edges"] == []


def test_kanban_visibility_matches_project_management_scope(
    project_manager_access: ProjectManagerAccess,
) -> None:
    access = project_manager_access
    ids = {}
    for project in (access.project_a, access.project_b):
        folder_id = project.create(
            "folder", name="restricted", folder_type=project.folder_types[0]
        )
        ids[project.name] = project.create(
            "task",
            name="animation",
            folder_id=folder_id,
            task_type=project.task_types[0],
        )

    query = (
        "{ kanban(projects: ["
        + ", ".join(f'"{name}"' for name in ids)
        + "]) { edges { node { id projectName } } } }"
    )
    response = access.user.post("/graphql", json={"query": query})
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result.get("errors"), result
    nodes = [edge["node"] for edge in result["data"]["kanban"]["edges"]]
    assert {
        "id": ids[access.project_a.name],
        "projectName": access.project_a.name,
    } in nodes
    assert all(node["id"] != ids[access.project_b.name] for node in nodes)

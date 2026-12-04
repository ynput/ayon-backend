"""A project is cached in Redis (`project-data`), so a write must drop the
cache when the others can see it: after its transaction commits.

Guest users are saved to the project inside a transaction of the caller.
A cache dropped before that commit is filled again by the next read,
with the project as it was before the write, and stays like that for an hour.

Each round reads the project (so the cache is warm), then adds a guest user
while other clients keep reading it. Once the write returns, the guest
user must be listed.

The caches are keyed by the project name, so a rename must drop them as well:
a project renamed back would be served as it was before the first rename.

The project list is cached too and refreshed after the commit. A deploy
assigns the new project to users before that, in the same transaction.
"""

import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace

import httpx

from .conftest import TempProject, create_temp_project

READERS = 4
ROUNDS = 20


def guest_users(project: TempProject) -> set[str]:
    response = project.api.get(f"/api/projects/{project.name}/guests")
    assert response.status_code == 200, response.text
    return {user["email"] for user in response.json()["users"]}


def add_guest_user(project: TempProject, email: str) -> None:
    """Add a guest user while other clients read the project."""
    writing = threading.Event()
    done = threading.Event()

    def read() -> None:
        while not done.is_set():
            guest_users(project)
            writing.set()

    with ThreadPoolExecutor(READERS) as pool:
        readers = [pool.submit(read) for _ in range(READERS)]
        try:
            assert writing.wait(30), "No read finished"
            response = project.api.post(
                f"/api/projects/{project.name}/guests", json={"email": email}
            )
        finally:
            done.set()
        for reader in readers:
            reader.result()
    assert response.status_code == 200, response.text


def test_guest_user_is_listed_after_concurrent_reads(temp_project: TempProject):
    for i in range(ROUNDS):
        email = f"guest{i}@example.com"
        assert email not in guest_users(temp_project)

        add_guest_user(temp_project, email)
        assert email in guest_users(temp_project), f"Old project cached (round {i})"


#
# Rename
#


def rename_project(api: httpx.Client, name: str, new_name: str) -> None:
    response = api.post(f"/api/projects/{name}/rename", json={"name": new_name})
    assert response.status_code == 204, response.text


@contextmanager
def renamed(project: TempProject) -> Iterator[TempProject]:
    """Rename the project, give it the original name back afterwards."""
    new_name = f"{project.name}_renamed"
    rename_project(project.api, project.name, new_name)
    try:
        yield replace(project, name=new_name)
    finally:
        rename_project(project.api, new_name, project.name)


def project_label(project: TempProject) -> str | None:
    response = project.api.get(f"/api/projects/{project.name}")
    assert response.status_code == 200, response.text
    return response.json().get("label")


def folder_names(project: TempProject) -> set[str]:
    response = project.api.get(f"/api/projects/{project.name}/folders")
    assert response.status_code == 200, response.text
    return {folder["name"] for folder in response.json()["folders"]}


def create_folder(project: TempProject, name: str) -> None:
    project.create(
        "folder",
        name=name,
        folderType=project.folder_types[0],
        status=project.statuses[0],
    )


def test_project_renamed_back_is_not_served_from_cache(api: httpx.Client):
    with create_temp_project(api) as project:
        assert project_label(project) is None

        with renamed(project) as other:
            response = api.patch(f"/api/projects/{other.name}", json={"label": "New"})
            assert response.status_code == 204, response.text

        assert project_label(project) == "New"


def test_folders_of_project_renamed_back_are_not_served_from_cache(
    api: httpx.Client,
):
    with create_temp_project(api) as project:
        create_folder(project, "one")
        assert folder_names(project) == {"one"}

        with renamed(project) as other:
            create_folder(other, "two")

        assert folder_names(project) == {"one", "two"}


#
# Project list
#


def test_deploy_assigns_project_to_users_with_default_access_groups(
    api: httpx.Client,
):
    suffix = uuid.uuid4().hex[:8]
    group_url = f"/api/accessGroups/apitest_{suffix}/_"
    user_url = f"/api/users/apitest_{suffix}"
    assert api.put(group_url, json={}).status_code == 204
    try:
        response = api.put(
            user_url,
            json={"data": {"defaultAccessGroups": [f"apitest_{suffix}"]}},
        )
        assert response.status_code == 204, response.text

        with create_temp_project(api) as project:
            access_groups = api.get(user_url).json()["data"].get("accessGroups", {})
            assert access_groups.get(project.name) == [f"apitest_{suffix}"]
    finally:
        api.delete(user_url)
        api.delete(group_url)

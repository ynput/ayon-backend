"""A project is cached in Redis (`project-data`), so a write must drop the
cache when the others can see it: after its transaction commits.

Guest users are saved to the project inside a transaction of the caller.
A cache dropped before that commit is filled again by the next read,
with the project as it was before the write, and stays like that for an hour.

Each round reads the project (so the cache is warm), then adds a guest user
while other clients keep reading it. Once the write returns, the guest
user must be listed.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

from .conftest import TempProject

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

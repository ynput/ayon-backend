"""User endpoints (/api/users)."""

import uuid

import httpx

SECRETS = (
    "password",
    "apiKey",
    "apiKeys",
    "passwordResetRequest",
    "supportToken",
    "inviteRequest",
)


def test_get_user_hides_secrets(api: httpx.Client) -> None:
    """Reading another user never returns data that allows logging in as them."""
    name = f"apitest_{uuid.uuid4().hex[:8]}"
    response = api.put(f"/api/users/{name}", json={"password": uuid.uuid4().hex})
    assert response.status_code == 204, response.text
    try:
        response = api.get(f"/api/users/{name}")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert set(data).isdisjoint(SECRETS)
    finally:
        api.delete(f"/api/users/{name}")


def test_own_record_hides_secrets(api: httpx.Client) -> None:
    """Not even the user gets the data that allows logging in as them."""
    name = api.get("/api/users/me").json()["name"]
    for path in ("/api/users/me", f"/api/users/{name}", "/api/profile"):
        response = api.get(path)
        assert response.status_code == 200, response.text
        assert set(response.json().get("data", {})).isdisjoint(SECRETS), path
    response = api.get("/api/info")
    assert response.status_code == 200, response.text
    assert set(response.json()["user"].get("data", {})).isdisjoint(SECRETS)


def test_sessions_hide_secrets(api: httpx.Client) -> None:
    """Session endpoints return the user record without its secrets."""
    response = api.post("/api/auth/sessions", json={})
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    try:
        assert set(response.json()["user"].get("data", {})).isdisjoint(SECRETS)
        response = api.get("/api/auth/sessions")
        assert response.status_code == 200, response.text
        for session in response.json():
            assert set(session["user"].get("data", {})).isdisjoint(SECRETS)
    finally:
        api.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})


def test_manager_cannot_become_admin(api: httpx.Client) -> None:
    """A manager has no way to gain admin powers."""
    suffix = uuid.uuid4().hex[:8]
    manager, admin, created = f"apitest_m{suffix}", f"apitest_a{suffix}", []
    password = uuid.uuid4().hex + "Aa1!"  # managers get the complexity check

    def create(name: str, **data: object) -> None:
        response = api.put(
            f"/api/users/{name}", json={"password": password, "data": data}
        )
        assert response.status_code == 204, response.text
        created.append(name)

    try:
        create(manager, isManager=True)
        create(admin, isAdmin=True, inviteRequest={"time": 0, "token": "secret"})
        response = httpx.post(
            f"{api.base_url}/api/auth/login",
            json={"name": manager, "password": password},
        )
        assert response.status_code == 200, response.text
        assert set(response.json()["user"].get("data", {})).isdisjoint(SECRETS)
        headers = {"Authorization": f"Bearer {response.json()['token']}"}
        with httpx.Client(base_url=api.base_url, headers=headers) as client:
            # Creating an admin (or service) user
            name = f"apitest_n{suffix}"
            response = client.put(
                f"/api/users/{name}",
                json={
                    "password": password,
                    "data": {"isAdmin": True, "isService": True},
                },
            )
            assert response.status_code == 204, response.text
            created.append(name)
            data = api.get(f"/api/users/{name}").json()["data"]
            assert not data.get("isAdmin") and not data.get("isService")

            # Making themselves a service user
            response = client.patch(
                f"/api/users/{manager}", json={"data": {"isService": True}}
            )
            assert response.status_code == 204, response.text
            data = api.get(f"/api/users/{manager}").json()["data"]
            assert not data.get("isService")

            # Taking over an admin
            response = client.patch(
                f"/api/users/{admin}/password", json={"password": password + "X"}
            )
            assert response.status_code == 403, response.text
            assert client.delete(f"/api/users/{admin}").status_code == 403

            # Reading an admin's invite token
            response = client.get(f"/api/users/{admin}")
            assert response.status_code == 200, response.text
            assert "inviteRequest" not in response.json()["data"]
    finally:
        for name in created:
            api.delete(f"/api/users/{name}")

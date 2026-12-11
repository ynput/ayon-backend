"""UserEntity.as_user: what one user may see of another user's record."""

from ayon_server.entities import UserEntity
from ayon_server.entities.user import SECRET_USER_DATA_KEYS


def make_user(name: str, **data: object) -> UserEntity:
    secrets = dict.fromkeys(SECRET_USER_DATA_KEYS, "secret")
    return UserEntity(
        payload={"name": name, "data": {**secrets, "frontendPreferences": {}, **data}},
        exists=True,
    )


def test_own_record_without_secrets() -> None:
    user = make_user("alice")
    seen = user.as_user(user)
    assert seen.data == {"frontendPreferences": {}}
    assert user.data["password"] == "secret"  # the entity itself is unchanged


def test_manager_sees_record_without_secrets() -> None:
    manager = make_user("boss", isManager=True)
    seen = make_user("alice").as_user(manager)
    assert seen.name == "alice"
    assert seen.data == {"frontendPreferences": {}}


def test_others_see_basic_info_only() -> None:
    alice = make_user("alice", isAdmin=True)
    seen = alice.as_user(make_user("bob"))
    assert seen.name == "alice"
    assert seen.data == {}
    assert set(seen.attrib) <= {"fullName"}
    assert seen.created_at == alice.created_at

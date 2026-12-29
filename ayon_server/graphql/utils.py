from datetime import datetime
from typing import Any, Literal

from ayon_server.entities.user import UserEntity

ATTRIB_WHITELIST = [
    "fullName",
    "avatarUrl",
]


def process_attrib_data(
    data: dict[str, Any],
    *,
    user: UserEntity,
    project_name: str | None = None,
    list_attribute_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the attribute values the user can read.

    `data` are the resolved attribute values (see resolve_attrib), and
    for entity list items also the list item attributes
    (`list_attribute_config`), whose datetime values are converted.
    Scoped managers bypass attribute restrictions only within their project.
    """
    attr_limit: list[str] | Literal["all"] = []

    if user.is_guest:
        # Guest users have no access to attributes
        attr_limit = ["fullName"]

    elif user.is_manager or (project_name and user.is_project_manager(project_name)):
        attr_limit = "all"

    elif (perms := user.permissions(project_name)) is None:
        # This shouldn't happen - projects shouldn't load
        # without permissions, this would fail earlier
        # but just in case
        attr_limit = []

    elif perms.attrib_read.enabled:
        attr_limit = perms.attrib_read.attributes

    else:
        attr_limit = "all"

    if attr_limit != "all":
        for k in ATTRIB_WHITELIST:
            if k not in attr_limit:
                attr_limit.append(k)

    if not data:
        return {}

    result = {}
    for key, value in data.items():
        if not (attr_limit == "all" or key in attr_limit):
            continue
        # Datetime list item attributes are converted
        # (entity attributes are returned as they are stored)
        if (
            list_attribute_config
            and list_attribute_config.get(key) == "datetime"
            and isinstance(value, str)
        ):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                continue
        result[key] = value

    return result


def attrib_to_json(
    entity_type: str,
    data: dict[str, Any],
    names: list[str] | None = None,
    legacy_selection: str | None = None,
) -> dict[str, Any]:
    """Return attribute values for the `attrib` GraphQL field.

    - `names`: return only the given attributes (all by default)
    - `legacy_selection`: selection of the former typed `attrib` field
      (`attrib { fps rate: frameRate }`), rewritten by `LegacyAttribSelection`
      to `"fps rate:frameRate"`. Every selected attribute is returned
      (None when missing) under its alias.

    `data` are the resolved values (see resolve_attrib), which already
    include the inherited and default values.

    Values are validated when they are written, so they are returned
    as they are stored. Only datetimes (list item attributes)
    are converted to ISO strings (JSON).
    """

    def serialize(value: Any) -> Any:
        return value.isoformat() if isinstance(value, datetime) else value

    if legacy_selection is not None:
        result: dict[str, Any] = {}
        for item in legacy_selection.split():
            alias, _, name = item.partition(":")
            name = name or alias
            if name == "__typename":
                result[alias] = f"{entity_type.capitalize()}AttribType"
            else:
                result[alias] = serialize(data.get(name))
        return result

    if names is not None:
        return {name: serialize(data.get(name)) for name in names}
    return {name: serialize(value) for name, value in data.items()}

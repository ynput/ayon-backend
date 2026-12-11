__all__ = ["OPModel", "Field", "camelize"]

import re
from collections.abc import Iterable
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, GetCoreSchemaHandler
from pydantic_core import core_schema

from ayon_server.exceptions import BadRequestException
from ayon_server.models import (
    RestField as Field,  # backwards compatibility
)
from ayon_server.models import (
    RestModel as OPModel,  # backwards compatibility
)
from ayon_server.utils import camelize  # backwards compatibility

#
# Common constants and types used everywhere
#

Platform = Literal["windows", "linux", "darwin"]
# CPU architecture of desktop installers and dependency packages
Arch = Literal["x86_64", "arm64"]
ClientType = Literal["web", "desktop"]
SimpleValue = str | int | float | bool

AccessType = Literal[
    "create",
    "read",
    "update",
    "delete",
    "publish",
]

ProjectLevelEntityType = Literal[
    "folder",
    "product",
    "version",
    "representation",
    "task",
    "workfile",
]

TopLevelEntityType = Literal[
    "project",
    "user",
]

AttributeType = Literal[
    "string",
    "integer",
    "float",
    "boolean",
    "datetime",
    "list_of_strings",
    "list_of_integers",
    "list_of_any",
    "list_of_submodels",
    "dict",
]

VisibilityOptions = Literal[
    "all",
    "visible",
    "hidden",
]

#
# Common regexes
#

ENTITY_ID_REGEX = r"^[0-9a-f]{32}$"
ENTITY_ID_EXAMPLE = "c10d5bc73dcab7da4cba0f3e0b3c0aea"
TOPIC_REGEX = r"^[a-zA-Z][a-zA-Z0-9_\.\*]{2,64}$"

# labels should not contain single quotes or semicolons (sql injection prevention)
LABEL_REGEX = r"^[^';]*$"

# entity names
NAME_REGEX = r"^[a-zA-Z0-9_]([a-zA-Z0-9_\.\-]*[a-zA-Z0-9_])?$"
# statuses and type names (folder type, task type) can also contain spaces
STATUS_REGEX = r"^[a-zA-Z0-9_][a-zA-Z0-9_ \-]{1,64}[a-zA-Z0-9_]$"
TYPE_NAME_REGEX = r"^[a-zA-Z0-9_][a-zA-Z0-9_ \-]{0,64}[a-zA-Z0-9_]$"

# user names shouldn't start or end with underscores
USER_NAME_REGEX = r"^[a-zA-Z0-9][a-zA-Z0-9_\.\-]*[a-zA-Z0-9]$"

# project name cannot contain - / . (sql hard limit for schema names)
PROJECT_NAME_REGEX = r"^[a-zA-Z0-9_]+$"
ATTRIBUTE_NAME_REGEX = "^[a-zA-Z0-9]{2,64}$"
PROJECT_CODE_REGEX = r"^[a-zA-Z0-9_][a-zA-Z0-9_]*[a-zA-Z0-9_]$"

# api key can contain alphanumeric characters and hyphens
API_KEY_REGEX = r"^[a-zA-Z0-9\-]*$"
ADDON_NAME_REGEX = r"^[a-zA-Z0-9_][a-zA-Z0-9_\.\-]*[a-zA-Z0-9_]$"
SEMVER_REGEX = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"  # noqa: E501
EMAIL_REGEX = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"

# {platform}[-{distro}][-{arch}] (see ayon_server.helpers.platform_tags)
PLATFORM_TAG_REGEX = r"^(windows|linux|darwin)(-[a-z0-9]+)?(-(x86_64|arm64))?$"


def validate_name(name: str, regex: str = NAME_REGEX) -> str:
    """Validate name."""
    if not re.match(regex, name):
        raise BadRequestException(f"Name '{name}' does not match regex '{regex}'")
    return name


def validate_user_name(name: str) -> str:
    """Validate user name."""
    if not re.match(USER_NAME_REGEX, name):
        raise BadRequestException(
            f"User name '{name}' does not match regex '{USER_NAME_REGEX}'"
        )
    return name


def validate_email(email: str) -> str:
    """Validate email."""
    if not re.match(EMAIL_REGEX, email):
        raise BadRequestException(f"Invalid email: '{email}'")
    return email


def validate_email_list(emails: Iterable[str]) -> list[str]:
    """Validate list of emails."""
    return [validate_email(email) for email in emails]


def validate_name_list(names: Iterable[str], regex: str = NAME_REGEX) -> list[str]:
    """Validate list of names."""
    return [validate_name(name, regex) for name in names]


def validate_status_list(statuses: Iterable[str]) -> list[str]:
    """Validate list of statuses."""
    regex = STATUS_REGEX
    return [validate_name(status, regex) for status in statuses]


def validate_type_name_list(type_names: Iterable[str]) -> list[str]:
    """Validate list of type names."""
    regex = TYPE_NAME_REGEX
    return [validate_name(type_name, regex) for type_name in type_names]


def validate_user_name_list(names: Iterable[str]) -> list[str]:
    """Validate list of user names."""
    return [validate_user_name(name) for name in names]


def validate_topic_list(topics: Iterable[str]) -> list[str]:
    """Validate list of topics and turn them into LIKE patterns."""
    result = []
    for topic in topics:
        if not re.match(TOPIC_REGEX, topic):
            raise BadRequestException(
                f"Topic '{topic}' does not match regex '{TOPIC_REGEX}'"
            )
        # Escape "_" (any character in LIKE): an exact topic can then use
        # the btree index on topic instead of the slower trigram index
        result.append(topic.replace("_", "\\_").replace("*", "%"))
    return result


def sanitize_string_list(strings: Iterable[str]) -> list[str]:
    """Make list of strings safe to use in SQL queries."""
    return [s.replace("'", "''") for s in strings]


#
# Color types (for settings)
#


class _ColorHex(str):
    """Base for hex color strings (validated as plain strings)."""

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls, core_schema.str_schema()
        )


class ColorRGB_hex(_ColorHex):
    """Color in RGB hex format.

    Example: #ff0000
    """

    pass


class ColorRGBA_hex(_ColorHex):
    """Color in RGBA hex format.

    Example: #ff0000ff
    """

    pass


class ColorRGB_uint8(NamedTuple):
    """Color in RGB uint8 format.

    Example: (255, 0, 0)
    """

    r: int
    g: int
    b: int


class ColorRGBA_uint8(NamedTuple):
    """Color in RGBA uint8 format.
    Alpha is specified as float in range 0.0 - 1.0

    Example: (255, 0, 0, 1.0)
    """

    r: int
    g: int
    b: int
    a: float


class ColorRGB_float(NamedTuple):
    """Color in RGB float format.

    Example: (1.0, 0.0, 0.0)
    """

    r: float
    g: float
    b: float


class ColorRGBA_float(NamedTuple):
    """Color in RGBA float format.
    Alpha is specified as float in range 0.0 - 1.0

    Example: (1.0, 0.0, 0.0, 1.0)
    """

    r: float
    g: float
    b: float
    a: float


def normalize_to_dict(s: dict[Any, Any] | BaseModel) -> dict[Any, Any]:
    """Normalize the input data to a dictionary format.

    The input data can be either a dictionary or an instance of a Pydantic BaseModel.

    Raises:
    ValueError: If the input data is neither a dictionary nor a Pydantic BaseModel.
    """

    if isinstance(s, dict):
        return s
    elif isinstance(s, BaseModel):
        return s.model_dump()
    raise ValueError(f"Can't normalize {s}")

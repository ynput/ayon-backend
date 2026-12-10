import ipaddress
from typing import Annotated, Any

from pydantic import field_validator

from ayon_server.enum.enum_item import EnumItem
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis
from ayon_server.settings import BaseSettingsModel, SettingsField
from ayon_server.settings.overrides import extract_overrides

from .ayonconfig import ayonconfig


def get_frontend_flags_enum() -> list[EnumItem]:
    return [
        EnumItem(
            value="enable-legacy-version-browser",
            label="Enable legacy version browser page",
        ),
    ]


class CustomizationModel(BaseSettingsModel):
    login_background: Annotated[
        str | None,
        SettingsField(
            title="Login Background",
            disabled=True,
        ),
    ] = None

    studio_logo: Annotated[
        str | None,
        SettingsField(
            title="Studio Logo",
            disabled=True,
        ),
    ] = None

    motd: Annotated[
        str,
        SettingsField(
            title="Login Page Message",
            description="The message that is displayed to users on the login "
            "page. Markdown syntax is supported.",
            example="Welcome to Ayon!",
            widget="textarea",
        ),
    ] = ""

    frontend_flags: Annotated[
        list[str],
        SettingsField(
            title="Frontend Flags",
            description="A list of flags that will be passed to the frontend. "
            "These can be used to enable or disable frontend features.",
            default_factory=list,
            enum_resolver=get_frontend_flags_enum,
            widget="switchbox",
        ),
    ]


class AuthenticationModel(BaseSettingsModel):
    hide_password_auth: Annotated[
        bool,
        SettingsField(
            title="Hide Password Authentication",
            description="If enabled, password authentication will be hidden "
            "from the login page.",
        ),
    ] = False

    check_session_ip: Annotated[
        bool,
        SettingsField(
            title="Check Session IP",
            description="End a login session when the client IP address "
            "changes. This stops a stolen access token from being used "
            "from another network. Private addresses are never checked.",
            default_factory=lambda: not ayonconfig.disable_check_session_ip,
        ),
    ]

    session_ip_allowed_ranges: Annotated[
        list[str],
        SettingsField(
            title="Allowed Session IP Ranges",
            description="IP ranges in CIDR notation, for example "
            "198.51.100.0/24. A session stays valid when the client IP "
            "changes to another address in the same range. Use it when "
            "workstations get a new public IP regularly.",
            default_factory=lambda: [
                r.strip()
                for r in (ayonconfig.session_ip_allowed_ranges or "").split(",")
                if r.strip()
            ],
        ),
    ]

    @field_validator("session_ip_allowed_ranges")
    @classmethod
    def validate_session_ip_allowed_ranges(cls, value: list[str]) -> list[str]:
        result = []
        for item in value:
            item = item.strip()
            if not item:
                continue
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as e:
                raise ValueError(f"Invalid IP range: {item}") from e
            result.append(item)
        return result

    # TODO: For future use
    # users_can_change_email: Annotated[
    #     bool,
    #     SettingsField(
    #         title="Users Can Change Email",
    #         description="If enabled, users can change their email address "
    #         "in their profile settings.",
    #     ),
    # ] = True


class ProjectOptionsModel(BaseSettingsModel):
    project_code_regex: Annotated[
        str,
        SettingsField(
            title="Project Code Regex",
            description=(
                "A regular expression that is used "
                "to create project code from the project name."
            ),
        ),
    ] = "^.{0,3}"


class ChangelogSettingsModel(BaseSettingsModel):
    show_changelog_to_users: Annotated[
        bool,
        SettingsField(
            title="Show Changelog to Users",
            description="If enabled, the changelog will be shown to normal users.",
        ),
    ] = True


class CDNSettingsModel(BaseSettingsModel):
    default_cdn_resolver_url: Annotated[
        str,
        SettingsField(
            title="Default CDN Resolver URL",
            placeholder=ayonconfig.default_project_storage_cdn_resolver,
        ),
    ] = ""


class ServerConfigModel(BaseSettingsModel):
    _layout = "root"

    studio_name: Annotated[
        str,
        SettingsField(
            description="The name of the studio",
            example="Ynput",
        ),
    ] = ""

    server_url: Annotated[
        str,
        SettingsField(
            title="Server URL",
            description="Public URL of the server, used in links sent by email. "
            "Set automatically when an administrator first opens the web interface.",
            example="https://ayon.example.com",
        ),
    ] = ""

    customization: Annotated[
        CustomizationModel,
        SettingsField(
            title="Customization",
            description="Customization options for the web interface",
            default_factory=lambda: CustomizationModel(frontend_flags=[]),
        ),
    ]

    authentication: Annotated[
        AuthenticationModel,
        SettingsField(
            title="Authentication",
            description="Settings related to user authentication",
            default_factory=lambda: AuthenticationModel(),
        ),
    ]

    project_options: Annotated[
        ProjectOptionsModel,
        SettingsField(
            title="Project Options",
            default_factory=lambda: ProjectOptionsModel(),
        ),
    ]

    changelog: Annotated[
        ChangelogSettingsModel,
        SettingsField(
            title="Changelog Settings",
            description="Settings for the changelog feature",
            default_factory=lambda: ChangelogSettingsModel(),
        ),
    ]

    cdn: Annotated[
        CDNSettingsModel,
        SettingsField(
            title="CDN Settings",
            description="Settings for the CDN resolver",
            default_factory=CDNSettingsModel,
        ),
    ]


def migrate_server_config(config_dict: dict[str, Any]) -> dict[str, Any]:
    """Migrate the server configuration from the old format to the new format."""

    return config_dict


async def build_server_config_cache() -> dict[str, Any]:
    q = "SELECT value FROM public.config WHERE key = 'serverConfig'"
    res = await Postgres.fetchrow(q)
    if not res:
        data = {}
    else:
        data = res["value"]
    data = migrate_server_config(data)
    await Redis.set_json("server", "config", data)
    return data


async def get_server_config_overrides() -> dict[str, Any]:
    data = await Redis.get_json("server", "config")
    if data is None:
        return await build_server_config_cache()
    return data


async def get_authentication_config() -> AuthenticationModel:
    """Return the authentication section of the server configuration.

    Cheaper than get_server_config, so it can run on every request.
    """
    data = await get_server_config_overrides()
    return AuthenticationModel(**(data.get("authentication") or {}))


async def get_server_config() -> ServerConfigModel:
    """Return the server configuration."""
    data = await Redis.get_json("server", "config")
    if data is None:
        data = await build_server_config_cache()
    return ServerConfigModel(**data)


async def save_server_config_data(data: dict[str, Any]) -> None:
    await Postgres.execute(
        """
        INSERT INTO public.config (key, value)
        VALUES ('serverConfig', $1)
        ON CONFLICT (key) DO UPDATE SET value = $1
        """,
        data,
    )
    await build_server_config_cache()


def _recursive_merge(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge updates into base dictionary."""
    result = base.copy()
    for key, value in updates.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _recursive_merge(result[key], value)
        else:
            result[key] = value
    return result


async def update_server_config(
    updates: dict[str, Any],
) -> None:
    """Partially update the server configuration with the given updates.

    Accepts a dictionary of updates in the same structure as the ServerConfigModel.
    Keys that are not included in the updates will remain unchanged.
    """

    current_config = await get_server_config()
    current_dict = current_config.model_dump()
    updated_dict = _recursive_merge(current_dict, updates)

    # Validate and normalize; also drops any unknown keys
    original = ServerConfigModel()  # type: ignore[call-arg]
    validated = ServerConfigModel(**updated_dict)

    data = extract_overrides(original, validated)
    await save_server_config_data(data)

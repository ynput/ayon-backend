"""Server configuration object"""

import ipaddress
import os
from typing import Literal

from aiocache import caches
from pydantic import BaseModel, Field, field_validator

caches.set_config(
    {
        "default": {
            "cache": "aiocache.SimpleMemoryCache",
            "serializer": {"class": "aiocache.serializers.StringSerializer"},
        },
    }
)

LogLevel = Literal["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class AyonConfig(BaseModel):
    """Server configuration"""

    # We only need to handle AYON_RUN_MAINTENANCE here,
    # as RUN_SERVER and RUN_SETUP are handled outside the server.
    run_maintenance: bool = Field(
        default=True,
        description="Run maintenance procedure in the background "
        "in the main server container. "
        "Set to false when scaling the server to multiple instances.",
    )

    http_listen_address: str = Field(
        default="0.0.0.0",
        description="An address the API server listens on",
    )

    http_listen_port: int = Field(
        default=5000,
        description="A port the API server listens on",
    )

    api_modules_dir: str = Field(
        default="api",
        description="Path to the directory containing the API modules.",
    )

    avatar_dir: str = Field(
        default="/storage/server/avatars",
        description="Path to the directory containing the user avatars.",
    )

    addons_dir: str = Field(
        default="/addons",
        description="Absolute path to the directory containing the addons.",
    )

    frontend_dir: str = Field(
        default="/frontend",
        description="Path to the directory containing the frontend files.",
    )

    auth_pass_pepper: str = Field(
        default="supersecretpasswordpepper",
        description="A secret string used to salt the password hash.",
    )

    auth_pass_min_length: int = Field(
        default=8,
        description="Minimum password length.",
    )

    auth_pass_complex: bool = Field(
        default=True,
        description="Enforce using a complex password.",
    )

    redis_url: str = Field(
        default="redis://redis/",
        description="Connection string for Redis.",
        examples=["redis://user:password123@redis.example.com:6379"],
    )

    redis_channel: str = Field(
        default="pype:c",
        description="Redis channel name for system messages",
    )

    redis_key_prefix: str | None = Field(
        default=None,
        description="Redis keys prefix",
    )

    redis_pool_size: int = Field(
        100,
        gt=0,
        description=(
            "Maximum number of Redis connections per server process. "
            "When all of them are in use, requests wait for a free one."
        ),
        examples=[100],
    )

    redis_pool_timeout: int = Field(
        20,
        gt=0,
        description="Seconds to wait for a free Redis connection before failing",
        examples=[20],
    )

    redis_health_check_interval: int = Field(
        30,
        ge=0,
        description=(
            "Ping a pooled Redis connection before using it when it has been "
            "idle for longer than this many seconds. Detects connections to "
            "a Redis master that is gone (e.g. after a failover). 0 disables it."
        ),
        examples=[30],
    )

    redis_retries: int = Field(
        3,
        ge=0,
        description=(
            "How many times a Redis command is retried on a new connection "
            "after a connection error or timeout"
        ),
        examples=[3],
    )

    postgres_url: str = Field(
        default="postgres://ayon:ayon@postgres/ayon",
        description="Connection string for Postgres.",
        examples=["postgres://user:password123@postgres.example.com:5432/ayon"],
    )

    postgres_pool_size: int = Field(
        64,
        description="Postgres connection pool size",
        examples=[64],
    )

    postgres_pool_timeout: int = Field(
        20,
        description="Postgres connection pool timeout",
        examples=[20],
    )

    postgres_read_timeout: int = Field(
        120,
        ge=0,
        description="Statement timeout in seconds for streamed read queries. ",
        examples=[120],
    )

    session_ttl: int = Field(
        default=72 * 3600,
        description="Session lifetime in seconds",
    )

    trusted_proxy_hops: int = Field(
        default=1,
        ge=0,
        description="Number of reverse proxies in front of the server. "
        "The client IP is taken from X-Forwarded-For this many entries "
        "from the end. Set to 0 when the server is accessed directly.",
    )

    disable_check_session_ip: bool = Field(
        default=False,
        description="Default for 'Check Session IP' in the server "
        "configuration (disabled when true). The server configuration wins.",
    )

    session_ip_allowed_ranges: str | None = Field(
        default=None,
        description="Default for 'Allowed Session IP Ranges' in the "
        "server configuration: comma separated IP ranges in CIDR notation, "
        "for example '198.51.100.0/24,2001:db8::/32'. "
        "The server configuration wins.",
        examples=["198.51.100.0/24"],
    )

    max_concurent_user_sessions: int | None = Field(
        default=None,
        description="Maximum number of concurrent user sessions",
    )

    max_failed_login_attempts: int = Field(
        default=10,
        description="Maximum number of failed login attempts",
    )

    failed_login_ban_time: int = Field(
        default=600,
        description="Interval in seconds to ban IP addresses "
        "with too many failed login attempts",
    )

    motd: str | None = Field(
        default=None,
        description="Message of the day",
        examples=["Welcome to Ayon!"],
    )

    motd_path: str | None = Field(
        default="/storage/motd.md",
        description="Path to the MOTD file",
    )

    login_page_background: str | None = Field(
        default=None,
        description="Login page background image",
        examples=["https://example.com/background.jpg"],
    )

    login_page_brand: str | None = Field(
        default=None,
        description="Login page brand image",
        examples=["https://example.com/brand.png"],
    )

    geoip_db_path: str = Field(
        default="/storage/GeoLite2-City.mmdb",
        description="Path to the GeoIP database",
    )

    force_create_admin: bool = Field(
        default=False,
        description="Ensure creation of admin user on first run",
    )

    disable_rest_docs: bool = Field(
        default=False,
        description="Disable REST API documentation",
    )

    openapi_include_internal_endpoints: bool = Field(
        default=False,
        description="Include internal endpoints in the OpenAPI schema",
    )

    openapi_include_addon_endpoints: bool = Field(
        default=False,
        description="Include addon endpoints in the OpenAPI schema",
    )

    openapi_require_authentication: bool = Field(
        default=True,
        description="Require authentication for OpenAPI schema access",
    )

    use_git_suffix_for_addons: bool = Field(
        default=True,
        description="Use git suffix for addon versions. ",
    )

    log_retention_days: int = Field(
        default=7,
        description="Number of days to keep logs in the event log",
    )

    event_retention_days: int | None = Field(
        default=None,
        description="Number of days to keep events in the event log",
        examples=[90],
    )

    http_timeout: int = Field(
        default=120,
        description="The default timeout for HTTP requests the server uses "
        "to connect to external services",
    )

    offline_mode: bool = Field(
        False, description="Do not attempt to reach external services"
    )

    ynput_cloud_api_url: str | None = Field(
        "https://ynput.cloud",
        description="Ynput Cloud URL",
    )

    disable_feedback: bool = Field(
        default=False,
        description="Disable feedback and changelog features",
    )

    # Logging settings

    log_file: str | None = Field(
        default=None,
        description="Path to the log file",
        deprecated=True,
    )

    log_mode: Literal["text", "json"] = Field(
        default="text",
        description="Log output format",
    )

    log_level: LogLevel = Field(
        default="DEBUG",
        description="Log level for the console output",
    )

    log_context: bool = Field(
        default=False,
        description="Print log context along with the message",
    )

    log_level_db: LogLevel = Field(
        default="INFO",
        description="Log level stored in the event stream",
    )

    @field_validator("session_ip_allowed_ranges", mode="before")
    @classmethod
    def validate_session_ip_allowed_ranges(cls, value: str | None) -> str | None:
        if not value:
            return None
        for item in str(value).split(","):
            if item.strip():
                # raises ValueError for an invalid range
                ipaddress.ip_network(item.strip(), strict=False)
        return str(value)

    @field_validator("log_level", "log_level_db", mode="before")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        return value.upper()

    # Metrics settings

    metrics_api_key: str | None = Field(
        default=None,
        description="API key allowing access to the system metrics endpoint",
    )

    metrics_send_system: bool = Field(
        default=False,
        description="Send system metrics to Ynput Cloud",
    )

    metrics_send_saturated: bool = Field(
        default=False,
        description="Send saturated metrics to Ynput Cloud",
    )

    metrics_disabled: bool = Field(
        default=False,
        description="Disable metrics collection and sending to Ynput Cloud",
    )

    # Email settings

    email_from: str = Field("noreply@ynput.cloud", description="Email sender address")
    email_smtp_host: str | None = Field(None, description="SMTP server hostname")
    email_smtp_port: int | None = Field(None, description="SMTP server port")
    email_smtp_tls: bool = Field(False, description="Use SSL for SMTP connection")
    email_smtp_user: str | None = Field(None, description="SMTP server username")
    email_smtp_pass: str | None = Field(None, description="SMTP server password")

    # Project storage

    default_project_storage_type: Literal["local", "s3"] = Field(
        "local",
        description="Default project storage type",
    )

    default_project_storage_root: str = Field(
        default="/storage/server/projects",
        description="Path to the directory containing the project files."
        " such as comment attachments, thumbnails, etc.",
    )

    default_project_storage_bucket_name: str | None = Field(
        default=None,
        description="Default project storage bucket name (S3)",
    )

    default_project_storage_cdn_resolver: str | None = Field(
        default=None,
        description="Project files CDN resolver URL",
    )

    thumbnail_size: int = Field(
        default=500,
        description="Max width/height of generated thumbnails in pixels",
    )

    filmstrip_frames: int = Field(
        default=20,
        ge=2,
        le=100,
        description="Number of frames sampled from a video reviewable "
        "to create a filmstrip (hover-scrub thumbnail)",
    )

    filmstrip_frame_size: int = Field(
        default=480,
        ge=64,
        le=1280,
        description="Max width/height of a single filmstrip frame in pixels",
    )

    filmstrip_creation: Literal["auto", "on_upload", "off"] = Field(
        default="auto",
        description="When filmstrips are created. 'auto': when a reviewable "
        "is uploaded and on the first request for older videos, "
        "'on_upload': only when a reviewable is uploaded, "
        "'off': never (existing filmstrips are still served)",
    )

    filmstrip_concurrency: int = Field(
        default=2,
        ge=1,
        le=16,
        description="Max number of filmstrips created at the same time "
        "by one server instance. A 4K video takes up to ~0.6 GB of memory.",
    )

    # Temporary / workarounds

    limit_user_visibility: bool = Field(
        default=False,
        description=(
            "Limit user resolver for normal users to list "
            "only users within the same access groups. "
            "This is a temporary soultion that will be replaced with "
            "a new flag in the permissinon model in the future."
        ),
    )


#
# Load configuration from environment variables
#


def load_config() -> AyonConfig:
    """Load configuration"""
    prefix = "ayon_"
    env_data = {}
    for key, value in dict(os.environ).items():
        if not key.lower().startswith(prefix):
            continue

        key = key.lower().removeprefix(prefix)
        if key in AyonConfig.model_fields:
            # Replace deprecated endpoints

            if key == "ynput_cloud_api_url" and value == "https://im.ynput.cloud":
                value = "https://ynput.cloud"

            if (
                key == "default_project_storage_cdn_resolver"
                and value == "https://im.ynput.cloud/api/v1/cdn"
            ):
                value = "https://ynput.cloud/api/ayon/cdn"

            env_data[key] = value

    config = AyonConfig(**env_data)

    if (config.motd) is None and (config.motd_path is not None):
        if os.path.exists(config.motd_path):
            with open(config.motd_path) as motd_file:
                config.motd = motd_file.read()

    return config


ayonconfig = load_config()

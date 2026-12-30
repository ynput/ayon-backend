import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import urlparse

import httpx

from ayon_server.config import ayonconfig
from ayon_server.exceptions import (
    AyonException,
    ForbiddenException,
    ServiceUnavailableException,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis
from ayon_server.logging import logger
from ayon_server.types import Field, OPModel
from ayon_server.version import __version__

# Ynput Cloud refresh tokens. Anything else stored as `ynput_cloud_key`
# is the legacy instance key, which is upgraded to a refresh token on first use.
REFRESH_TOKEN_PREFIX = "ycrt_"
ACCESS_TOKEN_KEY = "ynput_cloud_access_token"
TOKEN_LOCK_KEY = "ynput_cloud_token_lock"
LEGACY_UPGRADE_BACKOFF_KEY = "ynput_cloud_legacy_upgrade_backoff"
# Refresh this long before the access token expires
ACCESS_TOKEN_MARGIN = 300
# Callers wait for the token request, keep it short
TOKEN_REQUEST_TIMEOUT = 10


class YnputCloudSubscriptionModel(OPModel):
    name: Annotated[str, Field(description="Name of the subscription")]
    product_type: Annotated[str, Field(description="Type of the subscription")]
    trial_end: Annotated[str | None, Field(description="End date of the trial")] = None


class AddonUpdateModel(OPModel):
    name: Annotated[str, Field(description="Name of the addon")]
    version: Annotated[str, Field(description="Version of the addon")]
    url: Annotated[str, Field(description="URL to download the addon")]


class YnputCloudInfoModel(OPModel):
    instance_id: Annotated[
        str,
        Field(
            description="Ynput cloud instance ID",
        ),
    ]

    instance_name: Annotated[
        str | None,
        Field(
            description="Name of the instance",
            example="ayon-staging",
        ),
    ] = None

    org_id: Annotated[
        str | None,
        Field(
            description="Organization ID",
        ),
    ] = None

    org_name: Annotated[
        str | None,
        Field(
            description="Name of the organization",
            example="Ynput",
        ),
    ] = None

    org_title: Annotated[
        str | None,
        Field(
            description="Name of the organization",
            example="Ynput",
            deprecated=True,
        ),
    ] = None

    managed: Annotated[
        bool,
        Field(
            description="Is the instance managed by Ynput Cloud?",
        ),
    ] = False

    collect_saturated_metrics: Annotated[
        bool,
        Field(
            description="Collect saturated metrics",
        ),
    ] = False

    subscriptions: Annotated[
        list[YnputCloudSubscriptionModel],
        Field(
            default_factory=list,
            description="List of subscriptions",
        ),
    ]

    connected: Annotated[
        bool,
        Field(
            description="Is the instance connected to Ynput Cloud?",
        ),
    ] = False

    server_url: Annotated[
        str | None,
        Field(
            description="Public URL of the instance known to Ynput Cloud",
            example="https://ayon.example.com",
        ),
    ] = None

    offline_mode: Annotated[
        bool,
        Field(
            description="AYON is in offline mode",
            default_factory=lambda: ayonconfig.offline_mode,
        ),
    ]


class CloudUtils:
    instance_id: str | None = None
    licenses_synced_at: float | None = None
    admin_exists: bool = False
    registry_auth: dict[str, Any] | None = None

    @classmethod
    async def get_admin_exists(cls) -> bool:
        if cls.admin_exists:
            return True
        query = "SELECT name FROM public.users WHERE data->>'isAdmin' = 'true'"
        if await Postgres.fetch(query):
            cls.admin_exists = True
            return True

        # If ynputcloud addon is active, we don't need to have local admin
        # as the auth is handled by Ynput Cloud.
        from ayon_server.addons.library import AddonLibrary

        library = AddonLibrary.getinstance()
        if await library.get_addon_by_variant("ynputcloud", "production"):
            cls.admin_exists = True
            return True

        return False

    @classmethod
    async def get_instance_id(cls) -> str:
        """Get the instance id"""
        if cls.instance_id:
            return cls.instance_id

        query = "SELECT value FROM public.config WHERE key = 'instanceId'"
        res = await Postgres.fetchrow(query)
        if not res or (instance_id := res["value"]) is None:
            raise AyonException(
                "Instance id not set. This shouldn't happen. "
                "Your database may be corrupted, please run the setup."
            )
        cls.instance_id = instance_id
        return instance_id

    @classmethod
    async def get_ynput_cloud_key(cls) -> str:
        """Get the Ynput Cloud key"""

        if ayonconfig.offline_mode:
            raise ServiceUnavailableException("AYON is in offline mode")

        ckey = await Redis.get("global", "ynput_cloud_key")

        if not ckey:
            query = "SELECT value FROM public.secrets WHERE name = 'ynput_cloud_key'"
            res = await Postgres.fetchrow(query)
            if not res:
                ckey = "none"
            else:
                ckey = res["value"]
            await Redis.set("global", "ynput_cloud_key", ckey)

        if isinstance(ckey, bytes):
            ckey = ckey.decode()

        if str(ckey).lower() == "none":
            raise ForbiddenException("Ayon is not connected to Ynput Cloud [ERR 2]")

        return ckey

    @classmethod
    async def get_api_headers(cls) -> dict[str, str]:
        if ayonconfig.offline_mode:
            raise ServiceUnavailableException("AYON is in offline mode")

        instance_id = await cls.get_instance_id()
        headers = {
            "x-ynput-cloud-instance": instance_id,
            "x-ynput-server-version": __version__,
        }
        if access_token := await cls.get_access_token():
            headers["Authorization"] = f"Bearer {access_token}"
        else:
            # Not upgraded yet (Ynput Cloud without refresh tokens)
            headers["x-ynput-cloud-key"] = await cls.get_ynput_cloud_key()
        return headers

    @classmethod
    @asynccontextmanager
    async def _token_lock(cls) -> AsyncIterator[None]:
        """Serialize changes of the stored credentials across server replicas.

        Not reentrant.
        """
        deadline = time.monotonic() + TOKEN_REQUEST_TIMEOUT * 2
        while not (lock := await Redis.acquire_lock("global", TOKEN_LOCK_KEY, 60)):
            if time.monotonic() > deadline:
                raise ServiceUnavailableException(
                    "Timed out waiting for the Ynput Cloud token"
                )
            await asyncio.sleep(0.2)
        try:
            yield
        finally:
            await Redis.release_lock("global", TOKEN_LOCK_KEY, lock)

    @classmethod
    async def get_access_token(cls) -> str | None:
        """Get a valid Ynput Cloud access token, refreshing it if needed.

        Returns None when only the legacy instance key can be used.
        Server replicas share the token through Redis and refresh it
        one at a time, because each refresh rotates the refresh token.
        """
        if token := await Redis.get("global", ACCESS_TOKEN_KEY):
            return token.decode() if isinstance(token, bytes) else str(token)

        async with cls._token_lock():
            # Another replica may have refreshed it while we waited
            if token := await Redis.get("global", ACCESS_TOKEN_KEY):
                return token.decode() if isinstance(token, bytes) else str(token)
            return await cls._refresh_access_token()

    @classmethod
    async def _refresh_access_token(cls) -> str | None:
        """Exchange the stored refresh token (or legacy key) for an access token.

        Call only while holding TOKEN_LOCK_KEY.
        """
        # Another replica may have rotated the token: read it from the database
        await Redis.delete("global", "ynput_cloud_key")
        secret = await cls.get_ynput_cloud_key()
        instance_id = await cls.get_instance_id()

        if secret.startswith(REFRESH_TOKEN_PREFIX):
            try:
                res = await cls._request_token(
                    {"instanceId": instance_id, "refreshToken": secret}
                )
            except httpx.HTTPError as e:
                raise ServiceUnavailableException(
                    f"Unable to reach Ynput Cloud: {e}"
                ) from e
            if res.status_code == 401:
                # Revoked, or another server with this instance ID (a clone)
                # rotated it. Only connecting again helps.
                logger.warning("Ynput Cloud refused the refresh token. Disconnecting.")
                await cls.remove_ynput_cloud_key()
                raise ForbiddenException(
                    "Ynput Cloud refused this server's credentials. If this server "
                    "is a copy of another one, reset its instance ID. "
                    "Then connect to Ynput Cloud again."
                )
            if res.status_code != 200:
                raise ServiceUnavailableException(
                    f"Unable to refresh the Ynput Cloud token [ERR {res.status_code}]"
                )
        else:
            # Legacy key: upgrade it, or keep using it if Ynput Cloud can't
            if await Redis.get("global", LEGACY_UPGRADE_BACKOFF_KEY):
                return None
            try:
                res = await cls._request_token(
                    {},
                    headers={
                        "x-ynput-cloud-instance": instance_id,
                        "x-ynput-cloud-key": secret,
                    },
                )
            except httpx.HTTPError as e:
                logger.debug(f"Unable to upgrade the Ynput Cloud key: {e}")
                await Redis.set("global", LEGACY_UPGRADE_BACKOFF_KEY, "1", ttl=3600)
                return None
            if res.status_code != 200:
                logger.debug(
                    f"Unable to upgrade the Ynput Cloud key [ERR {res.status_code}]"
                )
                await Redis.set("global", LEGACY_UPGRADE_BACKOFF_KEY, "1", ttl=3600)
                return None
            logger.info("Upgraded the Ynput Cloud key to a refresh token")

        return await cls._store_tokens(res.json())

    @classmethod
    async def _request_token(
        cls,
        payload: dict[str, str],
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        async with httpx.AsyncClient(timeout=TOKEN_REQUEST_TIMEOUT) as client:
            return await client.post(
                f"{ayonconfig.ynput_cloud_api_url}/api/ayon/token",
                json=payload,
                headers={"x-ynput-server-version": __version__, **(headers or {})},
            )

    @classmethod
    async def _store_tokens(cls, data: dict[str, Any]) -> str:
        access_token = str(data["accessToken"])
        if refresh_token := data.get("refreshToken"):
            # Before caching the access token: a crash must not lose it
            await cls._store_ynput_cloud_key(refresh_token)
        else:
            # Another replica has just rotated it and stored the new one
            await Redis.delete("global", "ynput_cloud_key")
        ttl = max(int(data["expiresIn"]) - ACCESS_TOKEN_MARGIN, 60)
        await Redis.set("global", ACCESS_TOKEN_KEY, access_token, ttl=ttl)
        return access_token

    @classmethod
    async def connect_with_code(cls, code: str) -> None:
        """Connect to Ynput Cloud with a one-time code from the connect page"""
        instance_id = await cls.get_instance_id()
        # A running refresh of the old token must not overwrite the new one
        async with cls._token_lock():
            try:
                res = await cls._request_token(
                    {"instanceId": instance_id, "code": code}
                )
            except httpx.HTTPError as e:
                raise ServiceUnavailableException(
                    f"Unable to reach Ynput Cloud: {e}"
                ) from e
            if res.status_code != 200:
                raise ForbiddenException(
                    "The Ynput Cloud connection has expired. Please connect again. "
                    f"[ERR {res.status_code}]"
                )
            await cls.clear_cloud_info_cache()
            await cls._store_tokens(res.json())

    @classmethod
    async def _store_ynput_cloud_key(cls, key: str) -> None:
        await Postgres.execute(
            """
            INSERT INTO public.secrets (name, value)
            VALUES ('ynput_cloud_key', $1)
            ON CONFLICT (name) DO UPDATE SET value = $1
            """,
            key,
        )
        await Redis.set("global", "ynput_cloud_key", key)

    @classmethod
    async def add_ynput_cloud_key(cls, key: str) -> None:
        async with cls._token_lock():
            await cls.clear_cloud_info_cache()
            await Redis.delete("global", ACCESS_TOKEN_KEY)
            await cls._store_ynput_cloud_key(key)

    @classmethod
    async def remove_ynput_cloud_key(
        cls,
        *,
        disconnect_instance: bool = False,
    ) -> None:
        """Remove the Ynput Cloud key from cache"""

        if disconnect_instance:
            try:
                headers = await cls.get_api_headers()
                async with httpx.AsyncClient(timeout=ayonconfig.http_timeout) as client:
                    await client.delete(
                        f"{ayonconfig.ynput_cloud_api_url}/api/ayon/info",
                        headers=headers,
                    )
            except Exception as e:
                logger.warning(f"Failed to disconnect from Ynput Cloud: {e}")

        query = "DELETE FROM public.secrets WHERE name = 'ynput_cloud_key'"
        await Postgres.execute(query)
        await cls.clear_cloud_info_cache()
        await Redis.delete("global", ACCESS_TOKEN_KEY)
        await Redis.delete("global", "ynput_cloud_key")

    @classmethod
    async def get_licenses(cls, refresh: bool = False) -> list[dict[str, Any]]:
        _ = refresh  # TODO: use this to invalidate the cache
        result = []
        async for row in Postgres.iterate("SELECT id, data FROM public.licenses;"):
            lic = {"id": row["id"], **row["data"]}
            result.append(lic)
        return result

    @classmethod
    async def get_extras(cls) -> str:
        return ""  # TODO: implement this

    @classmethod
    async def clear_cloud_info_cache(cls) -> None:
        await Redis.delete("global", "ynput_cloud_key")
        await Redis.delete("global", "cloudinfo")
        # retry the legacy key upgrade, e.g. after a server restart
        await Redis.delete("global", LEGACY_UPGRADE_BACKOFF_KEY)

    @classmethod
    async def get_cloud_info(cls, force: bool = False) -> YnputCloudInfoModel:
        instance_id = await cls.get_instance_id()
        try:
            await cls.get_ynput_cloud_key()  # raises when not connected
        except (ServiceUnavailableException, ForbiddenException):
            return YnputCloudInfoModel(
                instance_id=instance_id,
                subscriptions=[],
                offline_mode=ayonconfig.offline_mode,
            )

        data = await Redis.get_json("global", "cloudinfo")
        if (not data) or data.get("fetched_at", 0) < time.time() - 600 or force:
            return await cls.request_cloud_info(instance_id)
        return YnputCloudInfoModel(**data)

    @classmethod
    async def request_cloud_info(
        cls,
        instance_id: str,
        instance_key: str | None = None,
    ) -> YnputCloudInfoModel:
        """Fetch the instance info from Ynput Cloud and cache it.

        With `instance_key`, check that legacy key instead of the stored
        credentials (connecting with a key from an older Ynput Cloud).
        """
        try:
            if ayonconfig.offline_mode:
                raise ServiceUnavailableException()

            if instance_key:
                headers = {
                    "x-ynput-cloud-instance": instance_id,
                    "x-ynput-cloud-key": instance_key,
                    "x-ynput-server-version": __version__,
                }
            else:
                # inside the try: a failure is cached like any other
                headers = await cls.get_api_headers()

            # Short timeout: callers wait for it, and an unreachable cloud
            # must not hang them (the failure is cached for 10 minutes)
            async with httpx.AsyncClient(timeout=5) as client:
                url = f"{ayonconfig.ynput_cloud_api_url}/api/v1/me"
                res = await client.get(url, headers=headers)
                if res.status_code in [401, 403] and "Authorization" in headers:
                    # Retry once with a new access token. The refresh
                    # tells whether the credentials are still valid.
                    await Redis.delete("global", ACCESS_TOKEN_KEY)
                    headers = await cls.get_api_headers()
                    res = await client.get(url, headers=headers)
                if res.status_code in [401, 403]:
                    if "Authorization" not in headers:
                        await cls.remove_ynput_cloud_key()
                    raise ForbiddenException(
                        f"Unable to connect to Ynput Cloud [ERR {res.status_code}] "
                        "(not authorized)"
                    )

                if res.status_code >= 400:
                    raise ForbiddenException(
                        f"Unable to connect to Ynput Cloud [ERR {res.status_code}]"
                    )
                data = res.json()
                if not isinstance(data, dict):
                    raise ValueError(f"Invalid response from Ynput Cloud: {res.text}")
                data["connected"] = True

        except ServiceUnavailableException:
            data = {
                "instance_id": instance_id,
                "connected": False,
            }

        except Exception as e:
            logger.warning(f"Unable to connect to Ynput Cloud. Error: {e}")
            data = {
                "instance_id": instance_id,
                "connected": False,
            }

        data["fetched_at"] = time.time()
        await Redis.set_json("global", "cloudinfo", data)
        return YnputCloudInfoModel(**data)

    @classmethod
    async def get_addon_updates(
        cls,
        addons: dict[str, str],
        blacklist: list[str] | None = None,
    ) -> list[AddonUpdateModel]:
        """Ask Ynput Cloud which server addons to install or update.

        `addons` are the production bundle addons (name -> version).
        Returns a list of {"name", "version", "url"}.
        """
        headers = await cls.get_api_headers()  # raises in offline mode
        try:
            async with httpx.AsyncClient(timeout=ayonconfig.http_timeout) as client:
                res = await client.post(
                    f"{ayonconfig.ynput_cloud_api_url}/api/ayon/addon-updates",
                    headers=headers,
                    json={"addons": addons, "blacklist": blacklist or []},
                )
                res.raise_for_status()
        except Exception as e:
            logger.debug(f"Unable to connect to Ynput Cloud for addon updates: {e}")
            return []
        addon_data = res.json().get("addons", [])
        result = []
        for addon in addon_data:
            try:
                result.append(AddonUpdateModel(**addon))
            except Exception as e:
                logger.warning(
                    f"Invalid addon update data from Ynput Cloud: {addon}. Error: {e}"
                )
        return result

    @classmethod
    def is_official_download_link(cls, url: str) -> bool:
        """Check if the given URL is an official download link."""

        parsed = urlparse(url)

        return (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and (
                parsed.hostname == "ynput.cloud"
                or parsed.hostname.endswith(".ynput.cloud")
            )
        )

    @classmethod
    async def get_registry_auth_data(cls, *, force: bool = False) -> dict[str, Any]:
        if cls.registry_auth is not None and not force:
            return cls.registry_auth

        try:
            headers = await cls.get_api_headers()
        except Exception:
            return {"authorized": False}

        url = f"{ayonconfig.ynput_cloud_api_url}/api/ayon/repo-credentials"
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, headers=headers, timeout=3)
                response.raise_for_status()
                data = response.json()
                cls.registry_auth = data
                return data
        except Exception as e:
            logger.debug(f"Failed to fetch registry auth data: {e}")
            cls.registry_auth = {"authorized": False}

        return cls.registry_auth


#
# Deprecated functions. Kept for compatibility with old code.
#


async def get_instance_id() -> str:
    """Get the instance id.

    Deprecated, use CloudUtils.get_instance_id instead.
    """
    return await CloudUtils.get_instance_id()


async def get_ynput_cloud_key() -> str:
    """Get the Ynput Cloud key.

    Deprecated, use CloudUtils.get_ynput_cloud_key instead.
    """
    return await CloudUtils.get_ynput_cloud_key()


async def get_cloud_api_headers() -> dict[str, str]:
    """Get the headers for the market API"""
    return await CloudUtils.get_api_headers()


async def remove_ynput_cloud_key() -> None:
    """Remove the Ynput Cloud key from cache

    Deprecated, use CloudUtils.remove_ynput_cloud_key instead.
    """
    await CloudUtils.remove_ynput_cloud_key()

import os
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any, get_args

import aiocache
import aiofiles
import aioshutil
import httpx
from fastapi import Request
from fastapi.responses import RedirectResponse

from ayon_server.api.files import handle_upload
from ayon_server.config import ayonconfig
from ayon_server.config.serverconfig import get_server_config
from ayon_server.exceptions import AyonException, ForbiddenException, NotFoundException
from ayon_server.files.s3 import (
    S3Config,
    delete_s3_file,
    get_s3_file_info,
    get_signed_url,
    handle_s3_upload,
    list_s3_files,
    remote_to_s3,
    retrieve_s3_file,
    store_s3_file,
    store_s3_stream,
    stream_s3_file,
    upload_s3_file,
)
from ayon_server.helpers.cloud import CloudUtils
from ayon_server.helpers.download import download_file
from ayon_server.helpers.ffprobe import extract_media_info
from ayon_server.helpers.project_list import ProjectListItem, get_project_info
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis
from ayon_server.logging import logger
from ayon_server.models.file_info import FileInfo
from ayon_server.types import NAME_REGEX
from ayon_server.utils.request_coalescer import RequestCoalescer

from .common import FileGroup, StorageType
from .utils import list_local_files


class ProjectStorage:
    storage_type: StorageType = "local"
    root: str
    bucket_name: str | None = None
    cdn_resolver: str | None = None
    _s3_client: Any = None
    project_info: ProjectListItem | None

    def __init__(
        self,
        project_name: str,
        storage_type: StorageType,
        root: str,
        bucket_name: str | None = None,
        cdn_resolver: str | None = None,
        s3_config: S3Config | None = None,
    ):
        self.project_name = project_name
        self.storage_type = storage_type
        self.project_info = None
        self.root = root
        if storage_type == "s3":
            if not bucket_name:
                raise Exception("Bucket name is required")

            self.bucket_name = bucket_name
            self.s3_config = s3_config or S3Config()
        self.cdn_resolver = cdn_resolver

    def __repr__(self) -> str:
        return f"<ProjectStorage {self.project_name} {self.storage_type}>"

    def __str__(self) -> str:
        return f"{self.project_name} {self.storage_type} storage"

    # Base storage methods

    @classmethod
    async def default(cls, project_name: str) -> "ProjectStorage":
        return await _get_default_project_storage(project_name)

    @aiocache.cached()
    async def get_root(self) -> str:
        instance_id = await CloudUtils.get_instance_id()
        return self.root.format(instance_id=instance_id)

    # Common file management methods

    async def get_filegroup_dir(self, file_group: FileGroup) -> str:

        assert file_group in get_args(FileGroup), "Invalid file group"

        root = await self.get_root()
        project_dirname = self.project_name
        if self.storage_type == "s3":
            if self.project_info is None:
                self.project_info = await get_project_info(self.project_name)
            assert self.project_info  # mypy

            project_timestamp = int(self.project_info.created_at.timestamp())
            project_dirname = f"{self.project_name}.{project_timestamp}"
        return os.path.join(root, project_dirname, file_group)

    async def get_path(
        self,
        file_id: str,
        file_group: FileGroup = "uploads",
        *,
        sub_key: str | None = None,
    ) -> str:
        """Return the full path to the file on the storage

        In the case of S3, the resulting path is used as the key (relative
        path from the bucket), while in the case of local storage, it's
        the full path to the file on the disk.

        Blobs are additionally grouped by `sub_key` (the blob kind).
        """
        _file_id = file_id.replace("-", "")
        # Hex only: the ID becomes a path, so "/" or "." must never get through
        if not re.fullmatch(r"[0-9a-fA-F]{32}", _file_id):
            raise ValueError(f"Invalid file ID: {file_id}")

        file_group_dir = await self.get_filegroup_dir(file_group)
        if file_group == "blobs":
            if not (sub_key and re.fullmatch(NAME_REGEX, sub_key)):
                raise ValueError(f"Invalid blob kind: {sub_key}")
            file_group_dir = os.path.join(file_group_dir, sub_key)

        # Take first two characters of the file ID as a subdirectory
        # to avoid having too many files in a single directory
        sub_dir = _file_id[:2]
        return os.path.join(
            file_group_dir,
            sub_dir,
            _file_id,
        )

    #
    # Getting files out of the storage
    #

    async def get_signed_url(
        self,
        file_id: str,
        file_group: FileGroup = "uploads",
        ttl: int = 3600,
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> str:
        """Return a signed URL to access the file on the storage over HTTP

        This method is only supported for S3 storages.
        """
        if self.storage_type == "s3":
            path = await self.get_path(file_id, file_group=file_group)
            assert self.bucket_name  # mypy
            return await get_signed_url(
                self,
                path,
                ttl,
                content_type=content_type,
                content_disposition=content_disposition,
            )
        raise Exception("Signed URLs are only supported for S3 storage")

    async def get_cdn_link(
        self,
        file_id: str,
        *,
        ynput_shared: bool = False,
    ) -> RedirectResponse:
        """Return a signed URL to access the file on the CDN over HTTP

        This method is only supported for CDN-enabled storages.
        """
        if self.cdn_resolver is None:
            raise AyonException("CDN is not enabled for this project")
        if self.project_info is None:
            self.project_info = await get_project_info(self.project_name)
        assert self.project_info  # mypy
        project_timestamp = int(self.project_info.created_at.timestamp())

        coalesce = RequestCoalescer()

        data = await coalesce(
            _get_cdn_link,
            self.cdn_resolver,
            self.project_name,
            project_timestamp,
            file_id,
            ynput_shared=ynput_shared,
        )

        url = data["url"]
        cookies = data.get("cookies", {})
        response = RedirectResponse(url=url, status_code=302)
        for key, value in cookies.items():
            response.set_cookie(
                key,
                value,
                httponly=True,
                secure=True,
                samesite="none",
            )
        return response

    #
    # Putting files into the storage
    #

    async def upload_file(self, file_id: str, file_path: str) -> None:
        """Store the locally accessible project file on the storage"""

        target_path = await self.get_path(file_id)
        if self.storage_type == "local":
            target_dir = os.path.dirname(target_path)
            os.makedirs(target_dir, exist_ok=True)
            await aioshutil.copyfile(file_path, target_path)
        elif self.storage_type == "s3":
            await upload_s3_file(self, target_path, file_path)

    async def handle_upload(
        self,
        request: Request,
        file_id: str,
        file_group: FileGroup = "uploads",
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> int:
        """Handle file upload request

        Takes an incoming FastAPI request and saves the file to the
        project storage. Returns the number of bytes written.
        """
        logger.debug(f"Uploading file {file_id} to {self} ({file_group})")
        path = await self.get_path(file_id, file_group=file_group)
        if self.storage_type == "local":
            return await handle_upload(request, path)
        elif self.storage_type == "s3":
            return await handle_s3_upload(
                self,
                request,
                path,
                content_type=content_type,
                content_disposition=content_disposition,
            )
        raise Exception("Unknown storage type")

    async def upload_from_remote(
        self,
        url: str,
        file_id: str,
        file_group: FileGroup = "uploads",
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> FileInfo:
        """Upload file from a remote source

        Returns the number of bytes written.
        """
        logger.debug(f"Uploading file {file_id} to {self} ({file_group}) from {url}")
        path = await self.get_path(file_id, file_group=file_group)
        if self.storage_type == "local":
            return await download_file(
                url,
                path,
                headers=headers,
                params=params,
                method=method,
                timeout=timeout,
            )
        elif self.storage_type == "s3":
            return await remote_to_s3(
                self,
                url,
                path,
                headers=headers,
                params=params,
                method=method,
                timeout=timeout,
            )
        raise Exception("Unknown storage type")

    #
    # Delete files
    #

    async def unlink(
        self,
        file_id: str,
        file_group: FileGroup = "uploads",
        *,
        sub_key: str | None = None,
    ) -> bool:
        """Delete file from the storage if exists

        Database is not affected. Should be used for temporary files,
        (files that weren't stored to the DB yet), or for cleaning up
        files with missing DB records.
        """

        path = await self.get_path(file_id, file_group=file_group, sub_key=sub_key)
        if self.storage_type == "local":
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.error(f"Failed to delete file: {e}")
                return False

            directory = os.path.dirname(path)
            if os.path.isdir(directory) and (not os.listdir(directory)):
                try:
                    os.rmdir(directory)
                except Exception as e:
                    logger.error(f"Failed to delete directory on {self}: {e}")
            return True

        elif self.storage_type == "s3":
            assert self.bucket_name  # mypy
            try:
                await delete_s3_file(self, path)
            except Exception as e:
                logger.error(f"Failed to delete file: {e}")
                return False
            return True
        else:
            raise Exception("Unknown storage type")

    async def delete_file(self, file_id: str) -> None:
        """Delete file from the storage and database"""

        if not await self.unlink(file_id):
            raise Exception("Failed to delete file")

        query = f"""
            DELETE FROM project_{self.project_name}.files
            WHERE id = $1
        """
        await Postgres.execute(query, file_id)
        # After the record: a filmstrip stored by a running creation is then
        # either deleted here, or by the creation, which finds no record
        await self.delete_filmstrip(file_id)
        query = f"""
            WITH updated_activities AS (
                SELECT
                    id,
                    jsonb_set(
                        data,
                        '{{files}}',
                        (
                            SELECT jsonb_agg(elem)
                            FROM jsonb_array_elements(data->'files') elem
                            WHERE elem->>'id' != '{file_id}'
                        )
                    ) AS new_data
                FROM
                    project_{self.project_name}.activities
                WHERE
                    data->'files' @> jsonb_build_array(
                        jsonb_build_object('id', '{file_id}')
                    )
            )
            UPDATE project_{self.project_name}.activities
            SET data = updated_activities.new_data
            FROM updated_activities
            WHERE activities.id = updated_activities.id;
        """

        await Postgres.execute(query)

    async def delete_unused_files(self) -> None:
        """Delete project files that are not referenced in any activity."""

        query = f"""
            SELECT id FROM project_{self.project_name}.files
            WHERE activity_id IS NULL
            AND updated_at < NOW() - INTERVAL '5 minutes'
        """

        async for row in Postgres.iterate(query):
            logger.debug(f"Deleting unused file {row['id']} from {self}")
            try:
                await self.delete_file(row["id"])
            except Exception:
                pass

    #
    # Media info extraction
    #

    async def get_file_info(
        self,
        file_id: str,
        file_group: FileGroup = "uploads",
    ) -> FileInfo:
        finfo = {}
        res = await Postgres.fetchrow(
            f"""
            SELECT size,
            data->>'mime' as content_type,
            data->>'filename' as filename,
            data->'mediaInfo' as media_info
            FROM project_{self.project_name}.files
            WHERE id = $1
            """,
            file_id,
        )
        if res:
            finfo.update(dict(res))

        path = await self.get_path(file_id, file_group=file_group)
        if self.storage_type == "local":
            try:
                finfo["size"] = os.path.getsize(path)
            except FileNotFoundError:
                raise NotFoundException(f"File {file_id} not found on {self}") from None
            return FileInfo(**finfo)
        elif self.storage_type == "s3":
            result = await get_s3_file_info(self, path)
            if finfo:
                result.filename = finfo["filename"]
                result.content_type = finfo["content_type"]
                result.media_info = finfo.get("media_info")
                return result

        raise AyonException("Unknown storage type")

    async def extract_media_info(self, file_id: str) -> dict[str, Any]:
        """Extract media info from the file

        Returns a dictionary with media information.
        """
        if self.storage_type == "local":
            path = await self.get_path(file_id)
        elif self.storage_type == "s3":
            path = await self.get_signed_url(file_id)
        else:
            raise AyonException("Unknown storage type")
        return await extract_media_info(path)

    # Thumbnail methods
    # Used for storing original images of the thumbnail
    # in order to keep database size small

    async def store_thumbnail(self, thumbnail_id: str, payload: bytes) -> None:
        """Store the thumbnail image in the storage."""
        logger.debug(f"Storing thumbnail {thumbnail_id} to {self}")
        path = await self.get_path(thumbnail_id, file_group="thumbnails")
        if self.storage_type == "local":
            directory, _ = os.path.split(path)
            if not os.path.isdir(directory):
                try:
                    os.makedirs(directory)
                except Exception as e:
                    raise AyonException(f"Failed to create directory: {e}") from e

            try:
                async with aiofiles.open(path, "wb") as f:
                    await f.write(payload)
            except Exception as e:
                raise AyonException(f"Failed to write file: {e}") from e
        elif self.storage_type == "s3":
            return await store_s3_file(self, path, payload)

    async def get_thumbnail(self, thumbnail_id: str) -> bytes:
        """Retrieve the thumbnail image from the storage.

        Raises `FileNotFoundError` if the thumbnail is not found.
        """
        path = await self.get_path(thumbnail_id, file_group="thumbnails")
        if self.storage_type == "local":
            try:
                async with aiofiles.open(path, "rb") as f:
                    return await f.read()
            except FileNotFoundError as e:
                raise FileNotFoundError(
                    f"Thumbnail {thumbnail_id} not found on {self}"
                ) from e
            except Exception as e:
                raise AyonException(f"Failed to read file: {e}") from e
        return await retrieve_s3_file(self, path)

    async def delete_thumbnail(self, thumbnail_id: str) -> None:
        """Delete the thumbnail image from the storage.

        Fail silently if the thumbnail is not found.
        """
        logger.debug(f"Deleting thumbnail {thumbnail_id} from {self}")
        await self.unlink(thumbnail_id, file_group="thumbnails")

    # Filmstrip methods
    # Filmstrips are sprite sheets of evenly sampled frames of a video file,
    # used for hover-scrub previews. They are stored under the ID of
    # the source file and always served by the server, which browsers cache.

    async def store_filmstrip(
        self,
        file_id: str,
        payload: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        """Store the filmstrip image of a file in the storage."""
        logger.debug(f"Storing filmstrip of {file_id} to {self}")
        path = await self.get_path(file_id, file_group="filmstrips")
        if self.storage_type == "local":
            directory, _ = os.path.split(path)
            try:
                os.makedirs(directory, exist_ok=True)
            except Exception as e:
                raise AyonException(f"Failed to create directory: {e}") from e

            # Write atomically, so the image is never served incomplete
            temp_path = f"{path}.{os.getpid()}.{time.monotonic_ns()}.tmp"
            try:
                async with aiofiles.open(temp_path, "wb") as f:
                    await f.write(payload)
                os.replace(temp_path, path)
            except Exception as e:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
                raise AyonException(f"Failed to write file: {e}") from e
        elif self.storage_type == "s3":
            return await store_s3_file(
                self,
                path,
                payload,
                content_type=content_type,
            )

    async def get_filmstrip(self, file_id: str) -> bytes:
        """Retrieve the filmstrip image of a file from the storage.

        Raises `FileNotFoundError` if the filmstrip is not found.
        """
        path = await self.get_path(file_id, file_group="filmstrips")
        if self.storage_type == "local":
            try:
                async with aiofiles.open(path, "rb") as f:
                    return await f.read()
            except FileNotFoundError as e:
                raise FileNotFoundError(
                    f"Filmstrip of {file_id} not found on {self}"
                ) from e
            except Exception as e:
                raise AyonException(f"Failed to read file: {e}") from e
        return await retrieve_s3_file(self, path)

    async def delete_filmstrip(self, file_id: str) -> None:
        """Delete the filmstrip image of a file from the storage.

        Fail silently if the filmstrip is not found.
        """
        await self.unlink(file_id, file_group="filmstrips")

    # Blob methods
    # Used by BlobStorage to store arbitrary addon payloads

    async def store_blob(
        self,
        kind: str,
        blob_id: str,
        payload: bytes | AsyncIterator[bytes],
    ) -> int:
        """Store the blob payload in the storage.

        Existing payload is overwritten. Returns the number of bytes written.
        """
        logger.debug(f"Storing blob {kind}/{blob_id} to {self}")
        path = await self.get_path(blob_id, file_group="blobs", sub_key=kind)

        if self.storage_type == "local":
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # Write to a temporary file first, so a failed write
            # does not corrupt the existing payload
            tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
            size = 0
            try:
                async with aiofiles.open(tmp_path, "wb") as f:
                    if isinstance(payload, bytes):
                        await f.write(payload)
                        size = len(payload)
                    else:
                        async for chunk in payload:
                            await f.write(chunk)
                            size += len(chunk)
                os.replace(tmp_path, path)
            except BaseException:
                try:
                    os.remove(tmp_path)
                except FileNotFoundError:
                    pass
                raise
            return size

        elif self.storage_type == "s3":
            if isinstance(payload, bytes):
                await store_s3_file(self, path, payload)
                return len(payload)
            return await store_s3_stream(self, path, payload)

        raise AyonException("Unknown storage type")

    async def get_blob(self, kind: str, blob_id: str) -> bytes:
        """Retrieve the whole blob payload from the storage.

        Raises `FileNotFoundError` if the payload is not found.
        """
        path = await self.get_path(blob_id, file_group="blobs", sub_key=kind)
        if self.storage_type == "local":
            async with aiofiles.open(path, "rb") as f:
                return await f.read()
        elif self.storage_type == "s3":
            return await retrieve_s3_file(self, path)
        raise AyonException("Unknown storage type")

    async def stream_blob(
        self,
        kind: str,
        blob_id: str,
        chunk_size: int = 1024 * 1024,
    ) -> AsyncGenerator[bytes]:
        """Yield the blob payload from the storage in chunks.

        Raises `FileNotFoundError` if the payload is not found.
        """
        path = await self.get_path(blob_id, file_group="blobs", sub_key=kind)
        if self.storage_type == "local":
            async with aiofiles.open(path, "rb") as f:
                while chunk := await f.read(chunk_size):
                    yield chunk
        elif self.storage_type == "s3":
            async for chunk in stream_s3_file(self, path, chunk_size):
                yield chunk
        else:
            raise AyonException("Unknown storage type")

    async def blob_exists(self, kind: str, blob_id: str) -> bool:
        """Check whether the blob payload is in the storage"""
        path = await self.get_path(blob_id, file_group="blobs", sub_key=kind)
        if self.storage_type == "local":
            return os.path.isfile(path)
        elif self.storage_type == "s3":
            try:
                await get_s3_file_info(self, path)
            except NotFoundException:
                return False
            return True
        raise AyonException("Unknown storage type")

    async def delete_blob(self, kind: str, blob_id: str) -> bool:
        """Delete the blob payload from the storage.

        Fail silently if the payload is not found.
        """
        logger.debug(f"Deleting blob {kind}/{blob_id} from {self}")
        return await self.unlink(blob_id, file_group="blobs", sub_key=kind)

    # Trash project storage
    # This is called when a project is deleted
    # It won't delete the files, instead it renames the local directory
    # We don't need to do this for S3 storages, because project storage
    # are created with unique name based on projcet creation timestamp

    async def trash(self) -> None:
        """Mark the project storage for deletion"""

        if self.storage_type == "local":
            logger.debug(f"Trashing project {self.project_name} storage")
            projects_root = await self.get_root()
            project_dir = os.path.join(projects_root, self.project_name)
            if not os.path.isdir(project_dir):
                return
            timestamp = int(time.time())
            new_dir_name = f"{self.project_name}.{timestamp}.trash"
            parent_dir = os.path.dirname(project_dir)
            new_dir = os.path.join(parent_dir, new_dir_name)
            try:
                os.rename(project_dir, new_dir)
            except Exception as e:
                logger.error(
                    f"Failed to trash project {self.project_name} storage: {e}"
                )
        if self.storage_type == "s3":
            # we cannot move the bucket, we'll create a new one with different timestamp
            # when we re-create the project
            pass

    # Listing stored files

    async def list_files(
        self, file_group: FileGroup = "uploads"
    ) -> AsyncGenerator[str]:
        """List all files in the storage for the project"""
        if self.storage_type == "local":
            projects_root = await self.get_root()
            project_dir = os.path.join(projects_root, self.project_name)
            group_dir = os.path.join(project_dir, file_group)

            if not os.path.isdir(group_dir):
                return

            async for f in list_local_files(group_dir):
                yield f
        elif self.storage_type == "s3":
            async for f in list_s3_files(self, file_group):
                yield f

        return


async def _get_default_project_storage(project_name: str) -> "ProjectStorage":
    server_config = await get_server_config()
    cdn_resolver = (
        server_config.cdn.default_cdn_resolver_url
        or ayonconfig.default_project_storage_cdn_resolver
        or None
    )
    if ayonconfig.default_project_storage_type == "local":
        return ProjectStorage(
            project_name,
            "local",
            ayonconfig.default_project_storage_root,
            cdn_resolver=cdn_resolver,
        )
    elif ayonconfig.default_project_storage_type == "s3":
        return ProjectStorage(
            project_name,
            "s3",
            ayonconfig.default_project_storage_root.lstrip("/"),
            bucket_name=ayonconfig.default_project_storage_bucket_name,
            cdn_resolver=cdn_resolver,
        )

    raise Exception("Unknown storage type. This should not happen.")


@Redis.cached(
    "cdn-link",
    "{project_name}:{project_timestamp}:{file_id}:{ynput_shared}",
    ttl=120,
)
async def _get_cdn_link(
    cdn_resolver,
    project_name,
    project_timestamp,
    file_id,
    ynput_shared=False,
) -> dict[str, Any]:
    payload = {
        "projectName": project_name,
        "projectTimestamp": project_timestamp,
        "fileId": file_id,
        "ynputShared": ynput_shared,
    }

    headers = await CloudUtils.get_api_headers()
    try:
        async with httpx.AsyncClient(timeout=ayonconfig.http_timeout) as client:
            res = await client.post(
                cdn_resolver,
                json=payload,
                headers=headers,
            )
    except Exception:
        raise AyonException("Failed to get CDN link") from None

    if res.status_code == 401:
        raise ForbiddenException("Unauthorized instance")

    if res.status_code >= 400:
        logger.error(f"CDN Error {res.status_code}: {res.text}")
        raise NotFoundException(f"Error {res.status_code} from CDN")

    try:
        return res.json()
    except ValueError:
        raise AyonException("Failed to get CDN link") from None

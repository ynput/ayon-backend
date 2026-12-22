import asyncio
import os
from typing import Any

import aiofiles
from fastapi import Response

from ayon_server.api.files import image_response_from_bytes
from ayon_server.config import ayonconfig
from ayon_server.entities import (
    FolderEntity,
    TaskEntity,
    UserEntity,
    VersionEntity,
    WorkfileEntity,
)
from ayon_server.exceptions import (
    AyonException,
    NotFoundException,
    ServiceUnavailableException,
    UnsupportedMediaException,
)
from ayon_server.files import Storages
from ayon_server.helpers.mimetypes import is_image_mime_type, is_video_mime_type
from ayon_server.helpers.thumbnails.common import get_fake_thumbnail, retrieve_thumbnail
from ayon_server.helpers.thumbnails.store_thumbnail import store_thumbnail
from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from ayon_server.utils.hashing import create_uuid
from ayon_server.utils.request_coalescer import RequestCoalescer

PREVIEW_SEMAPHORE = asyncio.Semaphore(3)


def get_last_frame_time(media_info: dict[str, Any]) -> float | None:
    """Return the time (in seconds) of the last frame, None if unknown.

    ffmpeg finds no frame at the full duration, so step back one frame
    (0.1s if the frame rate is unknown, enough for 10 fps and more).
    """
    duration = media_info.get("duration") or 0.0
    if duration <= 0:
        return None
    frame_rate = media_info.get("frameRate") or 0.0
    return max(duration - (1 / frame_rate if frame_rate else 0.1), 0.0)


def get_thumbnail_timestamp(
    media_info: dict[str, Any],
    duration_split: float,
) -> float | None:
    """Return the time (in seconds) of a video frame used for its thumbnail.

    `duration_split` is a fraction of the video duration (0 is the first
    frame, 0.5 the middle frame). The time is limited to the last frame.
    None (the first frame) is returned for images and very short videos.
    """
    duration = media_info.get("duration") or 0.0
    last_frame = get_last_frame_time(media_info)
    if duration_split <= 0 or duration <= 0.1 or last_frame is None:
        return None
    return min(duration * duration_split, last_frame)


async def create_video_thumbnail(
    video_path: str,
    *,
    timestamp: float | None = None,
    thumbnail: bool = True,
) -> bytes:
    """Create a thumbnail image, falling back to the first frame if needed.

    Returns the thumbnail image as bytes.
    """
    if timestamp is not None:
        try:
            if content := await _extract_video_thumbnail(
                video_path, timestamp=timestamp, thumbnail=thumbnail
            ):
                return content
        except Exception as e:
            logger.warning(f"Unable to create thumbnail at {timestamp}s: {e}")

    return await _extract_video_thumbnail(video_path, thumbnail=thumbnail)


async def get_file_still(project_name: str, file_id: str, timestamp: float) -> bytes:
    """Return a full-size frame of a project file at `timestamp` seconds.

    The time is limited to the last frame: a player paused at the end
    reports the full duration, where ffmpeg finds no frame.

    Raises NotFoundException if the file or the frame is not available.
    """
    row = await Postgres.fetchrow(
        f"SELECT data->'mediaInfo' AS media_info FROM project_{project_name}.files"
        " WHERE id = $1",
        file_id,
    )
    last_frame = get_last_frame_time((row and row["media_info"]) or {})
    if last_frame is not None:
        timestamp = min(timestamp, last_frame)

    storage = await Storages.project(project_name)
    if storage.storage_type == "local":
        path = await storage.get_path(file_id)
        if not os.path.isfile(path):
            raise NotFoundException("File not found")
    elif storage.storage_type == "s3":
        path = await storage.get_signed_url(file_id)
    else:
        raise AyonException("Unsupported storage type. This should not happen")

    # No first-frame fallback: the caller asked for this exact frame
    try:
        frame = await _extract_video_thumbnail(
            path, timestamp=timestamp, thumbnail=False
        )
    except Exception as e:
        logger.error(f"Failed to extract a frame from {project_name}/{file_id}: {e}")
        raise NotFoundException("No frame available at the given time")
    if not frame:
        raise NotFoundException("No frame available at the given time")
    return frame


async def _extract_video_thumbnail(
    video_path: str,
    *,
    timestamp: float | None = None,
    thumbnail: bool = True,
) -> bytes:
    async with PREVIEW_SEMAPHORE:
        async with aiofiles.tempfile.NamedTemporaryFile(
            suffix=".jpg", delete=True
        ) as temp_file:
            temp_path = str(temp_file.name)

            cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error"]

            if timestamp is not None:
                cmd.extend(["-ss", str(timestamp)])

            cmd.extend(["-y", "-i", video_path])
            if thumbnail:
                target_size = ayonconfig.thumbnail_size
                cmd.extend(
                    [
                        "-filter:v",
                        f"scale={target_size}:-1",
                    ]
                )

            cmd.extend(
                [
                    "-frames:v",
                    "1",
                    "-c:v",
                    "mjpeg",
                    temp_path,
                ]
            )

            safe_file_name = video_path.split("?")[0]
            logger.trace(f"Extracting still from {safe_file_name}")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                _, stderr = await proc.communicate()
            except asyncio.CancelledError:
                logger.warning("Thumbnail generation cancelled. Terminating ffmpeg.")
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    proc.kill()
                raise

            if proc.returncode != 0:
                stderr_str = stderr.decode()
                raise AyonException(f"FFMPeg failed: {stderr_str}")

            async with aiofiles.open(temp_path, "rb") as f:
                image_bytes = await f.read()

        return image_bytes


async def obtain_file_preview(
    project_name: str,
    file_id: str,
    *,
    thumbnail: bool = True,
    user: str | UserEntity | None = None,
    thumbnail_id: str | None = None,
    for_entity: FolderEntity
    | TaskEntity
    | VersionEntity
    | WorkfileEntity
    | None = None,
    duration_split: float | None = None,
) -> bytes:
    """Return a preview image for a file as bytes.

    `duration_split` selects the frame of a video used for a newly created
    preview (see `get_thumbnail_timestamp`), the first frame by default.

    Raises:
        - UnsupportedMediaException if the mimetype is not supported
        for preview generation.
        - NotFoundException if the file or file record is not found.
    """
    logger.trace(f"Retrieving file preview {project_name}/{file_id}")

    file_record = await Postgres.fetchrow(
        f"""
        SELECT size, data, thumbnail_id FROM project_{project_name}.files
        WHERE id = $1
        """,
        file_id,
    )

    if not file_record:
        raise NotFoundException("File record not found")

    if file_record["thumbnail_id"]:
        existing_thumbnail_id = file_record["thumbnail_id"]
        thumb_bytes = await retrieve_thumbnail(
            project_name=project_name,
            thumbnail_id=existing_thumbnail_id,
            mode="small" if thumbnail else "original",
        )
        if thumb_bytes:
            if for_entity and for_entity.thumbnail_id != existing_thumbnail_id:
                for_entity.thumbnail_id = existing_thumbnail_id
                await for_entity.save()
            return thumb_bytes
    file_data = file_record["data"] or {}
    expected_size = file_record["size"]
    mime_type = file_data.get("mime", "application/octet-stream")

    # Get the file location

    storage = await Storages.project(project_name)

    if storage.storage_type == "local":
        path = await storage.get_path(file_id)

        if not os.path.isfile(path):
            raise NotFoundException(
                f"Cannot obtain file {project_name}/{file_id} preview: media not found"
            )

        if os.path.getsize(path) != expected_size:
            logger.warning(f"File size mismatch for {project_name}/{file_id}")

    elif storage.storage_type == "s3":
        path = await storage.get_signed_url(file_id)

    else:
        raise AyonException("Unsupported storage type. This should not happen")

    if is_video_mime_type(mime_type) or is_image_mime_type(mime_type):
        timestamp = None
        if duration_split:
            timestamp = get_thumbnail_timestamp(
                file_data.get("mediaInfo") or {}, duration_split
            )
        try:
            pvw_bytes = await create_video_thumbnail(
                path, timestamp=timestamp, thumbnail=thumbnail
            )
        except Exception as e:
            logger.error(
                f"Error creating preview for {project_name}/{file_id}: {str(e)}"
            )
            pvw_bytes = get_fake_thumbnail()

        if thumbnail_id is None:
            thumbnail_id = create_uuid()

        user_name = user.name if isinstance(user, UserEntity) else user

        from ayon_server.helpers.mimetypes import guess_mime_type

        mime = guess_mime_type(pvw_bytes) or "image/jpeg"

        await store_thumbnail(
            project_name=project_name,
            thumbnail_id=thumbnail_id,
            payload=pvw_bytes,
            mime=mime,
            user_name=user_name,
            entity=for_entity,
        )
        await Postgres.execute(
            f"""
            UPDATE project_{project_name}.files
            SET updated_at = NOW(), thumbnail_id = $2
            WHERE id = $1
            """,
            file_id,
            thumbnail_id,
        )
        return pvw_bytes

    raise UnsupportedMediaException(
        f"Preview mode is not supported for {mime_type} files "
        f"({project_name}/{file_id})"
    )


async def get_file_preview_bytes(
    project_name: str,
    file_id: str,
    retries: int = 0,
) -> bytes:
    """Return a preview image for a file."""

    file_id = file_id.replace("-", "")
    assert len(file_id) == 32

    try:
        return await obtain_file_preview(project_name, file_id)
    except ServiceUnavailableException:
        await asyncio.sleep(0.2)
        if retries < 3:
            return await get_file_preview_bytes(project_name, file_id, retries + 1)
        raise ServiceUnavailableException("File preview service unavailable")


async def get_file_preview_response(
    project_name: str,
    file_id: str,
    retries: int = 0,
) -> Response:
    coalesce = RequestCoalescer()
    try:
        pvw_bytes = await coalesce(
            get_file_preview_bytes,
            project_name,
            file_id,
            retries,
        )

    except Exception as e:
        logger.error(f"Error getting file {project_name}/{file_id} thumbnail: {str(e)}")
        raise AyonException(f"Error getting file preview: {str(e)}") from e
    return image_response_from_bytes(pvw_bytes, headers={"X-File-ID": file_id})

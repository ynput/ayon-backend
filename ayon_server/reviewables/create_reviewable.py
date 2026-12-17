from warnings import deprecated

from ayon_server.activities.create_activity import create_activity
from ayon_server.activities.watchers.set_watchers import ensure_watching
from ayon_server.deprecations import AyonDeprecationWarning
from ayon_server.entities import UserEntity, VersionEntity
from ayon_server.events import EventStream
from ayon_server.files import Storages, create_project_file_record
from ayon_server.helpers.ffprobe import availability_from_media_info
from ayon_server.helpers.filmstrip import schedule_filmstrip_creation
from ayon_server.helpers.mimetypes import is_video_mime_type
from ayon_server.helpers.preview import obtain_file_preview
from ayon_server.logging import log_traceback
from ayon_server.reviewables.models import ReviewableAuthor, ReviewableModel
from ayon_server.utils.hashing import create_uuid


@deprecated(
    "check_valid_mime is a no-op: reviewables accept any file type",
    category=AyonDeprecationWarning,
)
def check_valid_mime(content_type: str) -> None:
    """Deprecated no-op, kept for addons that still import it."""


async def create_reviewable(
    version: VersionEntity,
    *,
    file_name: str,
    file_id: str,
    size: int,
    content_type: str,
    label: str | None = None,
    activity_id: str | None = None,
    user_name: str | None = None,
    sender: str | None = None,
    sender_type: str | None = None,
    create_events: bool = True,
    duration_split: float | None = None,
) -> ReviewableModel:
    """Creates a reviewable for a given version.

    The reviewable is created from a file that was uploaded,
    but its record was not yet created in the database!

    This is very very important!

    `duration_split` selects the video frame used for the thumbnail
    (see `get_thumbnail_timestamp`), the first frame by default.
    """

    project_name = version.project_name
    storage = await Storages.project(project_name)
    # Empty for files ffprobe can't read (non-media reviewables)
    media_info = await storage.extract_media_info(file_id)

    await create_project_file_record(
        project_name,
        file_name,
        size=size,
        content_type=content_type,
        additional_data={"mediaInfo": media_info},
        file_id=file_id,
        user_name=user_name,
    )

    # Create activity

    body = f"""Uploaded a reviewable '{label or file_name}'"""

    activity_id = await create_activity(
        version,
        "reviewable",
        body=body,
        files=[file_id],
        data={"reviewableLabel": label},
        user_name=user_name,
        bump_entity_updated_at=True,
        create_events=create_events,
    )

    summary = {
        "fileId": file_id,
        "versionId": version.id,
        "productId": version.product_id,
        "activityId": activity_id,
        "size": size,
        "filename": file_name,
        "label": label,
        "mimetype": content_type,
    }

    availability = availability_from_media_info(media_info)

    if availability in ["unknown", "ready"]:
        processing = None
    else:
        processing = None
        # if not await is_transcoder_available():
        #     processing = None
        # else:
        #     processing = ReviewableProcessingStatus(
        #         event_id=None,
        #         status="enqueued",
        #         description="In a transcoder queue",
        #     )

    if user_name:
        user = await UserEntity.load(user_name)
        await ensure_watching(version, user)
        author = ReviewableAuthor(name=user.name, full_name=user.attrib.fullName)
    else:
        author = ReviewableAuthor(name="system", full_name=None)

    # If a version doesn't have a thumbnail, assign the reviewable as a thumbnail.

    file_thumbnail_id = create_uuid()
    try:
        await obtain_file_preview(
            project_name,
            file_id,
            thumbnail=True,
            thumbnail_id=file_thumbnail_id,
            user=user_name,
            for_entity=version if version.thumbnail_id is None else None,
            duration_split=duration_split,
        )
    except Exception:
        log_traceback(
            f"Unable to create thumbnail for reviewable {file_id} "
            f"for version {version.id}"
        )

    # The thumbnail info of the version, its task and folder is invalidated
    # once the filmstrip is created
    if is_video_mime_type(content_type):
        schedule_filmstrip_creation(project_name, file_id)

    if create_events:
        await EventStream.dispatch(
            "reviewable.created",
            sender=sender,
            sender_type=sender_type,
            user=user_name,
            project=project_name,
            summary=summary,
            description=f"Reviewable '{file_name}' uploaded",
        )

    return ReviewableModel(
        file_id=file_id,
        activity_id=activity_id,
        filename=file_name,
        label=label,
        mimetype=content_type,
        availability=availability,
        media_info=media_info,
        created_from=None,
        processing=processing,
        author=author,
    )

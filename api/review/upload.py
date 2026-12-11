from fastapi import Query, Request

from ayon_server.api.dependencies import (
    CurrentUser,
    ProjectName,
    VersionID,
    XContentType,
    XFileName,
)
from ayon_server.entities.version import VersionEntity
from ayon_server.files import Storages
from ayon_server.helpers.anatomy import get_project_anatomy
from ayon_server.reviewables.create_reviewable import create_reviewable
from ayon_server.reviewables.models import ReviewableModel
from ayon_server.utils import create_uuid

from .router import router


@router.post("/versions/{version_id}/reviewables")
async def upload_reviewable(
    request: Request,
    user: CurrentUser,
    project_name: ProjectName,
    version_id: VersionID,
    x_file_name: XFileName,
    content_type: XContentType,
    label: str | None = Query(None, description="Label", alias="label"),
    apply_thumbnail_settings: bool = Query(
        False,
        description="Create the thumbnail from the video frame selected "
        "in the project anatomy (reviewables). The first frame is used otherwise.",
        alias="applyThumbnailSettings",
    ),
) -> ReviewableModel:
    """Uploads a reviewable for a given version."""

    version = await VersionEntity.load(project_name, version_id)
    await version.ensure_create_access(user)

    duration_split = None
    if apply_thumbnail_settings:
        anatomy = await get_project_anatomy(project_name)
        duration_split = anatomy.reviewables.thumbnail_duration_split

    file_id = create_uuid()
    content_disposition = f'inline; filename="{x_file_name}"'

    storage = await Storages.project(project_name)
    file_size = await storage.handle_upload(
        request,
        file_id,
        content_type=content_type,
        content_disposition=content_disposition,
    )

    return await create_reviewable(
        version,
        file_name=x_file_name,
        file_id=file_id,
        size=file_size,
        label=label,
        activity_id=None,
        content_type=content_type,
        user_name=user.name,
        duration_split=duration_split,
    )

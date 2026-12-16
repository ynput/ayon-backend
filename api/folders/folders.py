from fastapi import Query

from ayon_server.api.dependencies import CurrentUser, FolderID, ProjectName
from ayon_server.api.responses import EmptyResponse, EntityIdResponse
from ayon_server.entities import FolderEntity
from ayon_server.entities.models.folder import (
    FolderModel,
    FolderPatchModel,
    FolderPostModel,
)
from ayon_server.exceptions import BadRequestException
from ayon_server.helpers.hierarchy_cache import AYON_INTERNAL_FOLDER_NAME
from ayon_server.operations.project_level import ProjectLevelOperations

from .router import router

#
# [GET]
#


@router.get("/{folder_id}", response_model_exclude_none=True)
async def get_folder(
    user: CurrentUser,
    project_name: ProjectName,
    folder_id: FolderID,
) -> FolderModel:
    """Retrieve a folder by its ID."""

    folder = await FolderEntity.load(project_name, folder_id)
    await folder.ensure_read_access(user)
    return folder.as_user(user)


#
# [POST]
#


@router.post("", status_code=201)
async def create_folder(
    post_data: FolderPostModel,
    user: CurrentUser,
    project_name: ProjectName,
) -> EntityIdResponse:
    """Create a new folder."""

    if post_data.name.startswith(AYON_INTERNAL_FOLDER_NAME):
        raise BadRequestException("Reserved folder name")

    ops = ProjectLevelOperations(project_name, user=user)

    ops.create("folder", **post_data.model_dump(exclude_unset=True))
    res = await ops.process(can_fail=False, raise_on_error=True)
    folder_id = res.operations[0].entity_id
    assert folder_id is not None, "Folder ID is None. This should never happen."
    return EntityIdResponse(id=folder_id)


#
# [PATCH]
#


@router.patch("/{folder_id}", status_code=204)
async def update_folder(
    post_data: FolderPatchModel,
    user: CurrentUser,
    project_name: ProjectName,
    folder_id: FolderID,
) -> EmptyResponse:
    """Patch (partially update) a folder.

    Once there is a version published, the folder's name and hierarchy
    cannot be changed.
    """

    if post_data.name and post_data.name.startswith(AYON_INTERNAL_FOLDER_NAME):
        raise BadRequestException("Reserved folder name")

    ops = ProjectLevelOperations(project_name, user=user)
    ops.update("folder", folder_id, **post_data.model_dump(exclude_unset=True))
    await ops.process(can_fail=False, raise_on_error=True)
    return EmptyResponse()


#
# [DELETE]
#


@router.delete("/{folder_id}", status_code=204)
async def delete_folder(
    user: CurrentUser,
    project_name: ProjectName,
    folder_id: FolderID,
    force: bool = Query(False, description="Allow recursive deletion"),
) -> EmptyResponse:
    """Delete a folder.

    Returns 409 error in there's a published product in the folder or any of
    its subfolders. Otherwise, deletes the folder and all its subfolders.
    """

    ops = ProjectLevelOperations(project_name, user=user)

    # If `force` is true, all subfolders, as well as any products in those folders,
    # will be deleted. We don't need any additional ACL checks here,
    # as they are performed in the delete operation (global/scoped project
    # managers, or users with the `project.force_delete` access group permission)

    ops.delete("folder", folder_id, force=force)
    await ops.process(can_fail=False, raise_on_error=True)
    return EmptyResponse()

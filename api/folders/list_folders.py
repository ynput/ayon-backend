import asyncio
import datetime
import gzip
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import Query, Request, Response

from ayon_server.access.utils import AccessChecker
from ayon_server.api.dependencies import AllowGuests, CurrentUser, ProjectName
from ayon_server.helpers.hierarchy_cache import (
    FOLDER_LIST_NO_ATTRIB_NS,
    FOLDER_LIST_NS,
    NO_ATTRIB_KEYS,
    compress_folder_list,
    rebuild_hierarchy_cache,
)
from ayon_server.lib.redis import Redis
from ayon_server.logging import logger
from ayon_server.types import OPModel, VisibilityOptions
from ayon_server.utils import RequestCoalescer, json_dumps, json_loads

from .router import router

# This model is only used for the API documentaion,
# it is not actually used in the code as we stream the json response
# that is generated on the fly.


def _build_response(
    folder_list: list[dict[str, Any]],
    access_checker: AccessChecker,
    attrib_whitelist: set[str] | None = None,
    visibility: VisibilityOptions = "all",
) -> Response:
    def acl_checker(folder: dict[str, Any]) -> bool:
        return access_checker[folder["path"]]

    def visibility_checker(folder: dict[str, Any]) -> bool:
        if visibility == "all":
            return True
        if visibility == "visible":
            return folder["active"] and folder["visible"]
        return not folder["active"] or not folder["visible"]

    def attr_parser(folder: dict[str, Any]) -> dict[str, Any]:
        if attrib_whitelist is None:
            return folder

        # folder_list must not be mutated as it could be used
        # by other requests at the same time. therefore, if we
        # pop or filter attributes, we need to do that on a copy

        if attrib_whitelist == set():
            # sligthly faster than copying
            return {k: v for k, v in folder.items() if k not in NO_ATTRIB_KEYS}

        _filtered_attribs = {
            k: v for k, v in folder["attrib"].items() if k in attrib_whitelist
        }
        _filtered_own_attribs = [
            k for k in folder["ownAttrib"] if k in attrib_whitelist
        ]

        _folder = folder.copy()
        _folder["attrib"] = _filtered_attribs
        _folder["ownAttrib"] = _filtered_own_attribs
        return _folder

    return Response(
        json_dumps(
            # {"folders": list(map(attr_parser, filter(acl_checker, folder_list)))},
            {
                "folders": [
                    attr_parser(folder)
                    for folder in folder_list
                    if acl_checker(folder) and visibility_checker(folder)
                ]
            },
        ),
        media_type="application/json",
    )


class FolderListItem(OPModel):
    id: str
    path: str
    parent_id: str | None = None
    parents: list[str]
    name: str
    label: str | None = None
    folder_type: str
    has_tasks: bool = False
    has_children: bool = False
    has_reviewables: bool = False
    thumbnail_hash: str
    task_names: list[str] | None = None
    tags: list[str] | None = None
    status: str
    attrib: dict[str, Any] | None = None
    active: bool = True
    visible: bool = True
    own_attrib: list[str] | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    created_by: str | None = None
    updated_by: str | None = None


class FolderListModel(OPModel):
    detail: str
    folders: list[FolderListItem]


class FolderListLoader:
    _current_futures: dict[str, asyncio.Task[list[dict[str, Any]]]]
    _lock: asyncio.Lock
    _executor: ThreadPoolExecutor

    def __init__(self):
        self._current_futures = {}
        self._lock = asyncio.Lock()
        self._executor = ThreadPoolExecutor(max_workers=10)

    async def get_folder_list(self, project_name: str) -> list[dict[str, Any]]:
        coalesce = RequestCoalescer()
        return await coalesce(self._load_folders, project_name)

    async def _load_folders(self, project_name: str) -> list[dict[str, Any]]:
        logger.trace(f"Loading folders for project {project_name}")
        entities_data = await Redis.get(FOLDER_LIST_NS, project_name)
        if entities_data is None:
            return await rebuild_hierarchy_cache(project_name)
        body = await asyncio.to_thread(gzip.decompress, entities_data)
        return json_loads(body)["folders"]

    async def get_cached_response(self, project_name: str, attrib: bool) -> bytes:
        """Return the gzipped response listing all folders, as cached."""
        ns = FOLDER_LIST_NS if attrib else FOLDER_LIST_NO_ATTRIB_NS
        if (data := await Redis.get(ns, project_name)) is not None:
            return data
        # concurrent requests share one rebuild, which caches the response
        folder_list = await self.get_folder_list(project_name)
        if (data := await Redis.get(ns, project_name)) is not None:
            return data
        # invalidated during the rebuild, so it was not cached
        if not attrib:
            folder_list = [
                {k: v for k, v in folder.items() if k not in NO_ATTRIB_KEYS}
                for folder in folder_list
            ]
        return await compress_folder_list(folder_list)

    async def build_response(
        self,
        folder_list: list[dict[str, Any]],
        access_checker: AccessChecker,
        attrib_whitelist: set[str] | None = None,
        visibility: VisibilityOptions = "all",
    ) -> Response:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            _build_response,
            folder_list,
            access_checker,
            attrib_whitelist,
            visibility,
        )


folder_list_loader = FolderListLoader()


@router.get(
    "",
    response_class=Response,
    responses={200: {"model": FolderListModel}},
    dependencies=[AllowGuests],
)
async def get_folder_list(
    request: Request,
    user: CurrentUser,
    project_name: ProjectName,
    attrib: bool = Query(False, description="Include folder attributes"),
    visibility: VisibilityOptions = Query(
        "all",
        description=(
            "Filter folders by visibility, including ancestor folders. "
            "'visible' returns only visible folders; 'hidden' returns folders "
            "that are inactive themselves or have an inactive ancestor. "
            "'all' (default) returns both."
        ),
    ),
):
    """Return folders in the project, optionally filtered by visibility.

    This is a similar endpoint to /hierarchy, but the result
    is a flat list. additionally, this endpoint should be faster
    since it uses a cache. The cache is updated every time a
    folder is created, updated, or deleted.

    The endpoint handles ACL and optionally also returns folder attributes.
    """

    # The sole purpose of this endpoint is to provide a complete list of
    # folder to the user without blocking other requests. Fast.
    #
    # Project can contain thousands of folders and the result could be up to
    # several megabytes in size, so we need to be careful  not to block other
    # requests while fetching the list and processing the result.
    #
    # Folder list is cached in redis as the gzipped response (see hierarchy_cache).
    # Users who can read all folders get it as it is, for others it is parsed
    # to filter out the folders they cannot access.

    if user.is_guest:
        # We allow access to this endpoint for guest users
        # but at this moment, it retuns no folders.
        # In the future, we might want to allow access to certain folders
        # for guest users, so we keep the endpoint accessible.
        # This also prevents returning 403 error and flooding the UI with
        # error messages.
        return Response(
            json_dumps(
                {"detail": "Guest users cannot access this endpoint", "folders": []}
            ),
            media_type="application/json",
        )

    start_time = time.perf_counter()
    access_checker = AccessChecker()
    await access_checker.load(user, project_name, "read")

    elapsed_time = time.perf_counter() - start_time
    logger.trace(f"Loaded folder access list in {elapsed_time:.3f} seconds")

    attrib_whitelist: set[str] | None = None
    if not attrib:
        attrib_whitelist = set()

    elif not (user.is_manager or user.is_project_manager(project_name)):
        perms = user.permissions(project_name=project_name)
        if perms.attrib_read.enabled:
            attrib_whitelist = set(perms.attrib_read.attributes)
            logger.debug(f"{user} {project_name} attrib whitelist {attrib_whitelist}")

    if access_checker.is_none and visibility == "all" and not attrib_whitelist:
        # Nothing to filter out: no need to parse the cached list
        data = await folder_list_loader.get_cached_response(
            project_name, attrib_whitelist is None
        )
        headers = {"Vary": "Accept-Encoding"}
        if "gzip" in request.headers.get("accept-encoding", ""):
            headers["Content-Encoding"] = "gzip"
        else:
            data = await asyncio.to_thread(gzip.decompress, data)
        return Response(data, media_type="application/json", headers=headers)

    entities = await folder_list_loader.get_folder_list(project_name)
    return await folder_list_loader.build_response(
        entities, access_checker, attrib_whitelist, visibility=visibility
    )

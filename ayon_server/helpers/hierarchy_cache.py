import asyncio
import gzip
import time
from typing import Any

from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis
from ayon_server.logging import logger
from ayon_server.utils import json_dumps

AYON_INTERNAL_FOLDER_NAME = "__ayon_internal__"

REBUILD_QUERY = f"""

WITH RECURSIVE direct_versions AS (-- folders that directly own a version
    SELECT f.id
    FROM folders f
    WHERE EXISTS (
        SELECT 1
        FROM products p
        JOIN versions v ON v.product_id = p.id
        WHERE p.folder_id = f.id
    )
),

folder_with_versions AS ( -- folders with subfolders that have versions
    SELECT id FROM direct_versions
    UNION
    SELECT f.parent_id
    FROM folder_with_versions fwv
    JOIN folders f ON f.id = fwv.id
    WHERE f.parent_id IS NOT NULL
),

reviewables AS (
    SELECT DISTINCT p.folder_id
    FROM activity_feed af
    JOIN versions v ON v.id = af.entity_id
    JOIN products p ON p.id = v.product_id
    WHERE af.entity_type = 'version'
      AND af.activity_type = 'reviewable'
),

task_agg AS (
    SELECT folder_id,
           count(*)                 AS task_count,
           array_agg(DISTINCT name) AS task_names
    FROM tasks
    GROUP BY folder_id
)

SELECT
    f.id,
    f.parent_id,
    f.name,
    f.label,
    f.folder_type,
    f.status,
    f.attrib,
    f.tags,
    f.created_at,
    f.updated_at,
    f.created_by,
    f.updated_by,
    f.data->>'thumbnailHash' AS thumbnail_hash,
    ea.attrib AS all_attrib,
    ea.path   AS path,
    ea.active AS visible,
    f.active  AS active,
    COALESCE(t.task_count, 0)    AS task_count,
    COALESCE(t.task_names, '{{}}') AS task_names,
    (fwv.id IS NOT NULL)         AS has_versions,
    (r.folder_id IS NOT NULL)    AS has_reviewables

FROM folders f
JOIN exported_attributes ea
  ON ea.folder_id = f.id
LEFT JOIN task_agg t
  ON t.folder_id = f.id
LEFT JOIN folder_with_versions fwv
  ON fwv.id = f.id
LEFT JOIN reviewables r
  ON r.folder_id = f.id

WHERE NOT starts_with(ea.path, '{AYON_INTERNAL_FOLDER_NAME}');
"""


# The cached folder list is the gzipped response of the folder list endpoint
# (with and without the attributes), so it can be returned as it is.
FOLDER_LIST_NS = "project-folder-list"
FOLDER_LIST_NO_ATTRIB_NS = "project-folder-list-noattrib"
NO_ATTRIB_KEYS = ("attrib", "ownAttrib")


async def compress_folder_list(folders: list[dict[str, Any]]) -> bytes:
    """Return the folder list response body, gzipped."""
    body = json_dumps({"folders": folders}).encode()
    # zlib releases the GIL: other requests go on meanwhile
    return await asyncio.to_thread(gzip.compress, body, compresslevel=1)


async def invalidate_hierarchy_cache(project_name: str) -> None:
    """Drop the cached folder list, also one a running rebuild is about to write."""
    await Redis.incr("project-folders-gen", project_name, ttl=86400)
    await Redis.delete(FOLDER_LIST_NS, project_name)
    await Redis.delete(FOLDER_LIST_NO_ATTRIB_NS, project_name)


async def rebuild_hierarchy_cache(project_name: str) -> list[dict[str, Any]]:
    # ayon_server.entities imports this module
    from ayon_server.entities.core.attrib import attribute_library

    start_time = time.monotonic()
    generation = await Redis.get("project-folders-gen", project_name)

    result = []
    ids_with_children = set()
    async with Postgres.transaction():
        await Postgres.set_project_schema(project_name)
        stmt = await Postgres.prepare(REBUILD_QUERY)
        async for row in stmt.cursor(prefetch=1000):
            result.append(
                {
                    "id": row["id"],
                    "path": row["path"],
                    "parentId": row["parent_id"],
                    "parents": row["path"].strip("/").split("/")[:-1],
                    "name": row["name"],
                    "label": row["label"],
                    "folderType": row["folder_type"],
                    "hasTasks": row["task_count"] > 0,
                    "taskNames": row["task_names"],
                    "status": row["status"],
                    "attrib": row["all_attrib"],
                    "tags": row["tags"],
                    "ownAttrib": list(row["attrib"].keys()),
                    "hasReviewables": row["has_reviewables"],
                    "hasVersions": row["has_versions"],
                    "thumbnailHash": row["thumbnail_hash"] or row["id"][-6:],
                    "active": row["active"],
                    "visible": row["visible"],
                    "createdAt": row["created_at"],
                    "updatedAt": row["updated_at"],
                    "createdBy": row["created_by"],
                    "updatedBy": row["updated_by"],
                }
            )
            if row["parent_id"] is not None:
                ids_with_children.add(row["parent_id"])

    # Attributes, which folders do not inherit, have their own value or the
    # default (as in resolve_attrib), not a stale inherited value.
    # A changed default drops the cache (see apply_attribute_changes).
    defaults = attribute_library.not_inherited_defaults("folder")
    for folder in result:
        folder["hasChildren"] = folder["id"] in ids_with_children
        if defaults:
            attrib, own = folder["attrib"], folder["ownAttrib"]
            for k, v in defaults.items():
                if k not in own or attrib.get(k) is None:
                    attrib[k] = v

    no_attrib = [
        {k: v for k, v in folder.items() if k not in NO_ATTRIB_KEYS}
        for folder in result
    ]
    data = await compress_folder_list(result)
    no_attrib_data = await compress_folder_list(no_attrib)
    await Redis.set(FOLDER_LIST_NS, project_name, data, 3600)
    await Redis.set(FOLDER_LIST_NO_ATTRIB_NS, project_name, no_attrib_data, 3600)
    # invalidated while we were reading: what we just wrote may be stale
    if await Redis.get("project-folders-gen", project_name) != generation:
        await Redis.delete(FOLDER_LIST_NS, project_name)
        await Redis.delete(FOLDER_LIST_NO_ATTRIB_NS, project_name)
    elapsed_time = time.monotonic() - start_time
    logger.trace(
        f"Rebuilt hierarchy cache for {project_name} "
        f"with {len(result)} folders "
        f"in {elapsed_time:.2f}s"
    )
    return result

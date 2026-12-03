from ayon_server.lib.postgres import Postgres
from ayon_server.logging import logger
from maintenance.maintenance_task import ProjectMaintenanceTask

INDEXES = {
    "folder_attrib_idx": "folders USING gin(attrib);",
    "folder_type_idx": "folders(folder_type);",
    "folder_status_idx": "folders(status);",
    "folder_thumbnail_idx": "folders(thumbnail_id);",
    "hierarchy_path_idx": "hierarchy(path);",
    "exported_attributes_path_idx": "exported_attributes USING gin(path public.gin_trgm_ops);",  # noqa: E501
    "task_type_idx": "tasks(task_type);",
    "task_status_idx": "tasks(status);",
    "task_assignees_idx": "tasks USING gin(assignees);",
    "task_attrib_idx": "tasks USING gin(attrib);",
    "task_thumbnail_idx": "tasks(thumbnail_id);",
    "product_status_idx": "products(status);",
    "product_attrib_idx": "products USING gin(attrib);",
    "version_task_id_idx": "versions(task_id);",
    "version_status_idx": "versions(status);",
    "version_parent_version_idx": "versions(product_id, version DESC);",
    "version_attrib_idx": "versions USING gin(attrib);",
    "version_thumbnail_idx": "versions(thumbnail_id);",
    "version_product_corder_idx": "versions(product_id, creation_order DESC) WHERE version >= 0;",  # noqa: E501
    "version_product_status_corder_idx": "versions(product_id, status, creation_order DESC) WHERE version >= 0;",  # noqa: E501
    "version_product_status_version_idx": "versions(product_id, status, version DESC) WHERE version >= 0;",  # noqa: E501
    "representation_status_idx": "representations(status);",
    "representation_attrib_idx": "representations USING gin(attrib);",
    "workfile_parent_idx": "workfiles(task_id);",
    "workfile_thumbnail_idx": "workfiles(thumbnail_id);",
    "activity_origin_desc_idx": "activity_references (entity_type, entity_id, created_at DESC) WHERE reference_type = 'origin';",  # noqa: E501
    "activity_author_idx": "activities((data->>'author'));",  # noqa: E501
    "activity_watcher_idx": "activities((data->>'watcher')) WHERE activity_type = 'watch';",  # noqa: E501
}


class AddMissingProjectIndexes(ProjectMaintenanceTask):
    description = "Adding missing project indexes"

    async def main(self, project_name: str):

        # get the list of existing indices

        query = """
            SELECT indexname FROM pg_indexes
            WHERE schemaname = $1
            AND tablename IN (
                'folders',
                'tasks',
                'versions',
                'products',
                'representations',
                'workfiles',
                'hierarchy',
                'exported_attributes',
                'activities',
                'activity_references'
            );
        """
        # Project schemas are created unquoted, so Postgres stores the name lowercase
        result = await Postgres.fetch(query, f"project_{project_name.lower()}")

        existing_indexes = {row["indexname"] for row in result}

        for index_name, index_query_stub in INDEXES.items():
            if index_name in existing_indexes:
                continue

            query = f"CREATE INDEX IF NOT EXISTS {index_name} ON {index_query_stub}"

            logger.info(
                f"Creating missing index {index_name} for project {project_name}"
            )

            async with Postgres.transaction():
                await Postgres.set_project_schema(project_name)
                await Postgres.execute(query, timeout=300)

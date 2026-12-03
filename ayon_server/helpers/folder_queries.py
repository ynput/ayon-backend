def has_versions_sql(project_name: str, folder_id_column: str) -> str:
    """Return a boolean SQL expression telling whether a folder
    or any of its descendants has a version.

    `folder_id_column` is the column of the outer query holding the folder id,
    e.g. `folders.id`. Only the subtree of that folder is walked.
    """
    # Children are looked up in a lateral subquery fenced with OFFSET 0,
    # so each step is an index scan. As a plain join, the planner may scan
    # all folders for every row.
    return f"""
        EXISTS (
            WITH RECURSIVE subtree AS (
                SELECT {folder_id_column} AS id
                UNION ALL
                SELECT f.id FROM subtree s
                CROSS JOIN LATERAL (
                    SELECT id FROM project_{project_name}.folders
                    WHERE parent_id = s.id OFFSET 0
                ) f
            )
            SELECT 1 FROM subtree s
            JOIN project_{project_name}.products p ON p.folder_id = s.id
            JOIN project_{project_name}.versions v ON v.product_id = p.id
            OFFSET 0
        )
    """

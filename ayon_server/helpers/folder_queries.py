def has_versions_sql(project_name: str, folder_id_column: str) -> str:
    """Return a boolean SQL expression telling whether a folder
    or any of its descendants has a version.

    `folder_id_column` is the column of the outer query holding the folder id,
    e.g. `folders.id`. Only the subtree of that folder is walked.
    """
    return f"""
        EXISTS (
            WITH RECURSIVE subtree AS (
                SELECT {folder_id_column} AS id
                UNION ALL
                SELECT f.id
                FROM project_{project_name}.folders f
                JOIN subtree s ON f.parent_id = s.id
            )
            SELECT 1 FROM subtree s
            JOIN project_{project_name}.products p ON p.folder_id = s.id
            JOIN project_{project_name}.versions v ON v.product_id = p.id
            OFFSET 0
        )
    """

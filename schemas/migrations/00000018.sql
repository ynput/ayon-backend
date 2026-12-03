--
-- Add the thumbnail and workfile parent indexes to projects created before
-- they were added to the project schema. Without them, every thumbnail
-- upload scans the folders, tasks, versions and workfiles of the project,
-- and so does every workfile lookup by task.
--

DO $$
DECLARE rec RECORD;
BEGIN
  FOR rec IN
    SELECT nspname AS project_schema
    FROM pg_namespace
    WHERE nspname LIKE 'project_%'
    LOOP
        BEGIN
          EXECUTE 'SET LOCAL search_path TO ' || quote_ident(rec.project_schema);

          CREATE INDEX IF NOT EXISTS folder_thumbnail_idx ON folders(thumbnail_id);
          CREATE INDEX IF NOT EXISTS task_thumbnail_idx ON tasks(thumbnail_id);
          CREATE INDEX IF NOT EXISTS version_thumbnail_idx ON versions(thumbnail_id);
          CREATE INDEX IF NOT EXISTS workfile_parent_idx ON workfiles(task_id);
          CREATE INDEX IF NOT EXISTS workfile_thumbnail_idx ON workfiles(thumbnail_id);

        EXCEPTION
          WHEN OTHERS THEN
             RAISE WARNING 'Skipping schema % due to error: %', rec.project_schema, SQLERRM;
        END;
    END LOOP;
END $$;

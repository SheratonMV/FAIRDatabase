-- Owner in the natural keys (issue #29). Idempotent: re-running this file must be
-- a no-op.
--
-- Until now a sample row, legend or image was keyed by its dataset and its place in
-- the source (workbook, sheet, row; or zip and member). When a second user loaded a
-- workbook or zip of the same name, the upsert replaced the first user's row content
-- and kept the first user as owner. With the owner in the key each user has rows of
-- their own. Existing rows always fit the new keys (the old ones were stricter), so
-- no row changes.
--
-- The plugin loader runs every migration file on every boot. The old
-- *_dataset_source_key constraints are therefore dropped on every boot, outside the
-- guard that adds the owner keys: this also repairs a database where an earlier
-- boot's 003_dataset.sql put an old key back next to the owner key. 003_dataset.sql
-- in turn no longer adds an old key once the owner key exists. Both are needed: with
-- only this drop, 003 would add the old key again on every boot, and fail (rolling
-- back all of 003) once two users share a workbook or zip name.
DO $$
BEGIN
    ALTER TABLE _fd.imagehub_wells
        DROP CONSTRAINT IF EXISTS imagehub_wells_dataset_source_key;
    ALTER TABLE _fd.imagehub_images
        DROP CONSTRAINT IF EXISTS imagehub_images_dataset_source_key;
    ALTER TABLE _fd.imagehub_legends
        DROP CONSTRAINT IF EXISTS imagehub_legends_dataset_source_key;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'imagehub_wells_owner_source_key') THEN
        ALTER TABLE _fd.imagehub_wells ADD CONSTRAINT imagehub_wells_owner_source_key
            UNIQUE (dataset, owner_id, source_workbook, source_sheet, source_row);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'imagehub_images_owner_source_key') THEN
        ALTER TABLE _fd.imagehub_images ADD CONSTRAINT imagehub_images_owner_source_key
            UNIQUE (dataset, owner_id, source_zip, source_member);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'imagehub_legends_owner_source_key') THEN
        ALTER TABLE _fd.imagehub_legends ADD CONSTRAINT imagehub_legends_owner_source_key
            UNIQUE (dataset, owner_id, source_workbook, source_sheet);
    END IF;
END $$;

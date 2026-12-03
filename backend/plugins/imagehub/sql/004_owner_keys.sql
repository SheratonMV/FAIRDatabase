-- Owner in the natural keys (issue #29). Idempotent: re-running this file must be
-- a no-op.
--
-- Until now a sample row, legend or image was keyed by its dataset and its place in
-- the source (workbook, sheet, row; or zip and member). When a second user loaded a
-- workbook or zip of the same name, the upsert replaced the first user's row content
-- and kept the first user as owner. With the owner in the key each user has rows of
-- their own. Existing rows always fit the new keys (the old ones were stricter), so
-- no row changes.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'imagehub_wells_owner_source_key') THEN
        ALTER TABLE _fd.imagehub_wells
            DROP CONSTRAINT IF EXISTS imagehub_wells_dataset_source_key;
        ALTER TABLE _fd.imagehub_wells ADD CONSTRAINT imagehub_wells_owner_source_key
            UNIQUE (dataset, owner_id, source_workbook, source_sheet, source_row);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'imagehub_images_owner_source_key') THEN
        ALTER TABLE _fd.imagehub_images
            DROP CONSTRAINT IF EXISTS imagehub_images_dataset_source_key;
        ALTER TABLE _fd.imagehub_images ADD CONSTRAINT imagehub_images_owner_source_key
            UNIQUE (dataset, owner_id, source_zip, source_member);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'imagehub_legends_owner_source_key') THEN
        ALTER TABLE _fd.imagehub_legends
            DROP CONSTRAINT IF EXISTS imagehub_legends_dataset_source_key;
        ALTER TABLE _fd.imagehub_legends ADD CONSTRAINT imagehub_legends_owner_source_key
            UNIQUE (dataset, owner_id, source_workbook, source_sheet);
    END IF;
END $$;

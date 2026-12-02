-- Analysis runs: one row per run of an external tool (such as Cellpose) over a
-- selection of images. Idempotent: re-running this file must be a no-op.
--
-- The tool runs outside FAIRDatabase. imagehub records what went in (model
-- weights by sha256, parameters, the selected images) and what came out
-- (annotations with this run_id, metrics as the tool reported them). It does
-- not compute anything itself.
--
-- Owner rules as for the other imagehub tables: owner_id is the user who
-- started the run, the routes and commands check it, and fd_lockdown.sql
-- switches row level security on for every _fd table after the migrations.

CREATE TABLE IF NOT EXISTS _fd.imagehub_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id        uuid NOT NULL REFERENCES auth.users(id),
    dataset         text NOT NULL,
    tool            text NOT NULL,                 -- e.g. 'cellpose'
    tool_version    text,                          -- from results.json
    model_name      text,
    weights_sha256  text CHECK (weights_sha256 ~ '^[0-9a-f]{64}$'),
    weights_path    text,                          -- '<bucket>/<key>'
    parameters      jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- {"filter": {...as given...}, "image_ids": [...]}: the image list decides
    -- which results run-import accepts.
    selection       jsonb NOT NULL DEFAULT '{}'::jsonb,
    n_images        integer NOT NULL DEFAULT 0 CHECK (n_images >= 0),
    environment     jsonb NOT NULL DEFAULT '{}'::jsonb,
    code_commit     text,
    status          text NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'done', 'failed')),
    metrics         jsonb NOT NULL DEFAULT '{}'::jsonb,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    -- A running run has no end time; a closed one has.
    CONSTRAINT imagehub_runs_finished_check
        CHECK ((status = 'running') = (finished_at IS NULL))
);

CREATE INDEX IF NOT EXISTS imagehub_runs_owner_idx
    ON _fd.imagehub_runs (owner_id);
CREATE INDEX IF NOT EXISTS imagehub_runs_dataset_idx
    ON _fd.imagehub_runs (dataset, started_at);

-- Which run made an annotation. Null: drawn by hand or ground truth (VIA).
-- Deleting a run deletes the annotations it made, nothing else.
ALTER TABLE _fd.imagehub_annotations
    ADD COLUMN IF NOT EXISTS run_id uuid REFERENCES _fd.imagehub_runs(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS imagehub_annotations_run_idx
    ON _fd.imagehub_annotations (run_id) WHERE run_id IS NOT NULL;

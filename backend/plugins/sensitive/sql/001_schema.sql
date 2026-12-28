CREATE TABLE IF NOT EXISTS _fd.sensitive_user_keys (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id    uuid NOT NULL REFERENCES auth.users(id),
    user_id     uuid NOT NULL UNIQUE REFERENCES auth.users(id),
    public_key  bytea NOT NULL,
    fingerprint text NOT NULL,
    algo        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS _fd.sensitive_datasets (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id     uuid NOT NULL REFERENCES auth.users(id),
    dataset_id   bigint NOT NULL UNIQUE REFERENCES _fd.metadata_tables(id) ON DELETE CASCADE,
    column_names text[] NOT NULL,
    storage_path text NOT NULL,
    key_version  integer NOT NULL CHECK (key_version > 0),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS sensitive_datasets_owner_idx
    ON _fd.sensitive_datasets (owner_id);

CREATE TABLE IF NOT EXISTS _fd.sensitive_key_wraps (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id     uuid NOT NULL REFERENCES auth.users(id),
    dataset_id   bigint NOT NULL,
    key_version  integer NOT NULL CHECK (key_version > 0),
    recipient_id uuid NOT NULL REFERENCES auth.users(id),
    grant_user_id uuid,
    wrapped_key  bytea NOT NULL,
    wrapped_by   uuid NOT NULL REFERENCES auth.users(id),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (dataset_id, key_version, recipient_id),
    FOREIGN KEY (dataset_id) REFERENCES _fd.sensitive_datasets(dataset_id) ON DELETE CASCADE,
    FOREIGN KEY (dataset_id, grant_user_id)
        REFERENCES _fd.dataset_grants(dataset_id, user_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS sensitive_key_wraps_recipient_idx
    ON _fd.sensitive_key_wraps (recipient_id);
CREATE INDEX IF NOT EXISTS sensitive_key_wraps_grant_idx
    ON _fd.sensitive_key_wraps (dataset_id, grant_user_id);

CREATE TABLE IF NOT EXISTS _fd.sensitive_blob_removals (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id     uuid NOT NULL REFERENCES auth.users(id),
    dataset_id   bigint NOT NULL,
    storage_path text NOT NULL UNIQUE,
    key_version  integer NOT NULL CHECK (key_version > 0),
    reason       text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS sensitive_blob_removals_owner_idx
    ON _fd.sensitive_blob_removals (owner_id);
CREATE INDEX IF NOT EXISTS sensitive_blob_removals_dataset_idx
    ON _fd.sensitive_blob_removals (dataset_id);

-- Last day readers may open the current encrypted file, as signed by the owner
-- (fairseal --until). Stored so readers' tools can rebuild what the signature
-- covers; the server cannot change it without breaking the signature.
ALTER TABLE _fd.sensitive_datasets ADD COLUMN IF NOT EXISTS valid_until date;

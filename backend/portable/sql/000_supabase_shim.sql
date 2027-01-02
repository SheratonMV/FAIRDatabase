-- Supabase stand-in for portable mode (plain Postgres, no Supabase services).
--
-- The core and plugin schema files were written for a Supabase database. They
-- need three things plain Postgres does not have; this file creates them so
-- those files load unchanged:
--
--   1. auth.users  - the account table. Plugins link owner columns to it
--      (REFERENCES auth.users(id)) and look up e-mails in it. Portable login
--      (src/auth/backends.py, LocalAuth) stores the password hash here.
--   2. auth.uid()  - "who is calling", used inside the row-level access rules
--      (RLS policies). Flask connects as the database owner, which skips those
--      rules, exactly as in the Docker setup; the function only has to exist.
--   3. the anon / authenticated roles that fd_lockdown.sql grants to.
--
-- Safe to run on every boot (IF NOT EXISTS / CREATE OR REPLACE).

CREATE SCHEMA IF NOT EXISTS auth;

CREATE TABLE IF NOT EXISTS auth.users (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email              text NOT NULL UNIQUE,
    encrypted_password text NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    last_sign_in_at    timestamptz,
    -- Stored lower-case and trimmed, so "A@x.org" and "a@x.org " are one account.
    CONSTRAINT users_email_normalised CHECK (email = lower(btrim(email)))
);

CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid
LANGUAGE sql STABLE
AS $$
    SELECT NULLIF(current_setting('request.jwt.claim.sub', true), '')::uuid
$$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        CREATE ROLE anon NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        CREATE ROLE authenticated NOLOGIN;
    END IF;
END $$;

-- Nobody but the owner reads the password hashes.
REVOKE ALL ON auth.users FROM PUBLIC, anon, authenticated;

"""Fixtures for tests that need a real Postgres (see run_tempdb_tests.sh).

They only run against a throwaway database: FD_TEMPDB_DSN (app login, the
non-superuser `postgres` role, as in production) and FD_TEMPDB_ADMIN_DSN
(supabase_admin, used only to create test users) must be set, and the database
must contain the table public.fd_tempdb_marker, which the runner script creates.
Without all three, every test here is skipped.
"""
import os
import uuid

import psycopg2
import pytest


def _dsn(name):
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} not set; real-database tests run via run_tempdb_tests.sh")
    return value


def _require_marker(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.fd_tempdb_marker')")
        if cur.fetchone()[0] is None:
            pytest.skip("database is not marked as a throwaway test database")
    conn.rollback()


@pytest.fixture(scope="session")
def app_dsn():
    return _dsn("FD_TEMPDB_DSN")


@pytest.fixture(scope="session")
def admin_dsn():
    return _dsn("FD_TEMPDB_ADMIN_DSN")


@pytest.fixture
def conn(app_dsn):
    """A connection as the app's own database role."""
    connection = psycopg2.connect(app_dsn)
    _require_marker(connection)
    yield connection
    connection.rollback()
    connection.close()


@pytest.fixture
def other_conn(app_dsn):
    """A second, independent connection: 'someone else' editing meanwhile."""
    connection = psycopg2.connect(app_dsn)
    _require_marker(connection)
    yield connection
    connection.rollback()
    connection.close()


@pytest.fixture
def make_user(admin_dsn):
    """Create a real auth.users row with a role; returns its id."""
    connection = psycopg2.connect(admin_dsn)
    _require_marker(connection)

    def make(role):
        user_id = str(uuid.uuid4())
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO auth.users (id, email, instance_id, aud, role) "
                "VALUES (%s, %s, '00000000-0000-0000-0000-000000000000', "
                "'authenticated', 'authenticated')",
                (user_id, f"{user_id[:8]}@tempdb.test"),
            )
            cur.execute(
                "INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role",
                (user_id, role),
            )
        connection.commit()
        return user_id

    yield make
    connection.close()

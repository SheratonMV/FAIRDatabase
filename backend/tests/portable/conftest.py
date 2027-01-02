"""Fixtures for portable-mode tests (no Docker, no Supabase).

``portable_db`` starts a throw-away Postgres from the ``pgserver`` wheel in a
temporary folder, loads the same schema files the app loads at boot, and
removes everything afterwards. Without ``pgserver`` installed (the Docker
test venv) those tests are skipped; the rest run everywhere.

Run them with:  uv run --group dev pytest backend/tests/portable
"""
import glob
import importlib.util
import os
import secrets
import shutil
import tempfile
from pathlib import Path

import psycopg2
import pytest

BACKEND = Path(__file__).resolve().parents[2]

SCHEMA_FILES = [
    "portable/sql/000_supabase_shim.sql",
    "migrate_schema.sql",
    "rbac_schema.sql",
    "demo_schema.sql",
    *sorted(glob.glob(str(BACKEND / "kernel/sql/*.sql"))),
    *[f for p in ("pbpk", "imagehub", "sensitive")
      for f in sorted(glob.glob(str(BACKEND / f"plugins/{p}/sql/*.sql")))
      if "storage_policies" not in f],
    "fd_lockdown.sql",
]


@pytest.fixture
def portable_env(monkeypatch, tmp_path):
    """Portable mode switched on for one test, with its own storage folder."""
    monkeypatch.setenv("FAIRDB_MODE", "portable")
    monkeypatch.setenv("FAIRDB_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("FAIRDB_PUBLIC_URL", "http://127.0.0.1:5999")
    return tmp_path


@pytest.fixture(scope="session")
def portable_db():
    if importlib.util.find_spec("pgserver") is None:
        pytest.skip("pgserver not installed (run with `uv run --group dev pytest`)")
    from portable import pg

    # Not pytest's tmp_path: pytest makes those folders owner-only (mode 0o700),
    # which Python 3.12.4+ enforces on Windows with a strict access list. Run as
    # an administrator (as on CI), Postgres drops its privileges when it starts
    # and can then no longer open such a folder ("could not create directory
    # ...: File exists"). A real data folder is made with normal permissions,
    # so the test one is too.
    base = Path(tempfile.gettempdir()) / f"fairdb-test-{secrets.token_hex(4)}"
    base.mkdir()
    pg_dir = base / "data"
    password, port = pg.new_password(), pg.free_port()
    pg.init_cluster(pg_dir, "postgres", password, port)
    pg.start(pg_dir, pg_dir.parent / "postgres.log")
    params = dict(host="127.0.0.1", port=port, user="postgres",
                  password=password, dbname="postgres")
    conn = psycopg2.connect(**params)
    try:
        for f in SCHEMA_FILES:
            path = Path(f) if os.path.isabs(f) else BACKEND / f
            with conn.cursor() as cur:
                cur.execute(path.read_text(encoding="utf-8"))
            conn.commit()
    finally:
        conn.close()
    yield {"params": params, "pg_dir": pg_dir}
    pg.stop(pg_dir)
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def db_conn(portable_db):
    conn = psycopg2.connect(**portable_db["params"])
    yield conn
    conn.rollback()
    with conn.cursor() as cur:
        # Each test starts with no accounts.
        cur.execute("DELETE FROM _fd.user_roles")
        cur.execute("DELETE FROM auth.users")
    conn.commit()
    conn.close()

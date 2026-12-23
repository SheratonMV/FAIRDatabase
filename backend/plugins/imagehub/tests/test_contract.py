"""The plugin contract: roles, ownership, audit, delete, migrations, boundaries."""
import os
import re
import uuid

import pytest

from app import get_db
from config import supabase_extension
from plugins.imagehub.plugin import PLUGIN

from .test_image_flow import stack  # noqa: F401 (fixture)

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GONE = str(uuid.uuid4())
READ = {"admin", "curator", "accessor"}
WRITE = {"admin", "curator"}
# method, path, who may pass the role check. A row that does not exist gives 404
# after that check, so nothing real is touched.
ROUTES = [
    ("get", "/imagehub/ui", READ),
    ("get", f"/imagehub/ui/images/{GONE}", READ),
    ("get", "/imagehub/api/images?experiment=none", READ),
    ("get", f"/imagehub/api/images/{GONE}", READ),
    ("get", f"/imagehub/api/wells/{GONE}", READ),
    ("post", "/imagehub/api/upload", WRITE),
    ("post", "/imagehub/api/export", WRITE),
    ("get", f"/imagehub/api/exports/{GONE}/download", WRITE),
    ("delete", f"/imagehub/api/images/{GONE}", WRITE),
    ("delete", f"/imagehub/api/annotations/{GONE}", WRITE),
    ("delete", f"/imagehub/api/wells/{GONE}", WRITE),
    ("delete", f"/imagehub/api/exports/{GONE}", WRITE),
    ("delete", f"/imagehub/api/runs/{GONE}", WRITE),
]


def test_every_route_is_in_the_matrix(app):
    declared = {
        rule.rule for rule in app.url_map.iter_rules()
        if rule.endpoint.startswith("imagehub_routes.")
    }
    normalised = {re.sub(r"[0-9a-f-]{36}", "<id>", path.split("?")[0]) for _, path, _ in ROUTES}
    assert {re.sub(r"<uuid:\w+>", "<id>", rule) for rule in declared} == normalised


@pytest.mark.parametrize("role", ["admin", "curator", "accessor", "visualizer"])
def test_role_matrix(stack, role):  # noqa: F811
    stack["set_role"](role)
    client = stack["client"]
    for method, path, allowed in ROUTES:
        kwargs = {"json": {}} if method != "get" else {}
        status = getattr(client, method)(path, **kwargs).status_code
        if role in allowed:
            assert status != 403, f"{role} {method} {path}"
            assert status < 500, f"{role} {method} {path}: {status}"
        else:
            assert status == 403, f"{role} {method} {path}: {status}"


def test_not_logged_in_is_redirected(app):
    client = app.test_client()
    for method, path, _ in ROUTES:
        kwargs = {"json": {}} if method != "get" else {}
        assert getattr(client, method)(path, **kwargs).status_code == 302, path


def test_curator_cannot_delete_what_someone_else_owns(stack):  # noqa: F811
    app, client, image_id = stack["app"], stack["client"], stack["image_id"]
    with app.app_context():
        other = supabase_extension.client.auth.admin.create_user({
            "email": f"imagehub-other-{uuid.uuid4().hex[:10]}@test.com",
            "password": uuid.uuid4().hex, "email_confirm": True,
        }).user
        db = get_db()
        with db.cursor() as cur:
            cur.execute("UPDATE _fd.imagehub_images SET owner_id = %s WHERE id = %s", (str(other.id), image_id))
        db.commit()
    try:
        stack["set_role"]("curator")
        assert client.delete(f"/imagehub/api/images/{image_id}", json={}).status_code == 403
        assert client.get(f"/imagehub/api/images/{image_id}").status_code == 403
        stack["set_role"]("admin")
        assert client.get(f"/imagehub/api/images/{image_id}").status_code == 200
        assert client.delete(f"/imagehub/api/images/{image_id}", json={}).status_code == 200
    finally:
        with app.app_context():
            db = get_db()
            with db.cursor() as cur:
                cur.execute("DELETE FROM _fd.imagehub_images WHERE id = %s", (image_id,))
            db.commit()
            supabase_extension.client.auth.admin.delete_user(other.id)


def test_deleting_a_well_keeps_its_images_unlinked(stack):  # noqa: F811
    app, client, image_id = stack["app"], stack["client"], stack["image_id"]
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO _fd.imagehub_wells (owner_id, dataset, source_workbook, source_sheet, "
                "source_row, fields, props) VALUES (%s, 'spheroid_example', 'synthetic.xlsx', "
                "'S', 2, '{\"vid\": \"1\", \"well\": \"A1\"}', '{\"x\": 1}') RETURNING id",
                (stack["user_id"],),
            )
            well_id = str(cur.fetchone()[0])
            cur.execute("UPDATE _fd.imagehub_images SET well_id = %s, match_status = 'matched' WHERE id = %s", (well_id, image_id))
        db.commit()
    assert client.get(f"/imagehub/api/wells/{well_id}").get_json()["props"] == {"x": 1}
    response = client.delete(f"/imagehub/api/wells/{well_id}", json={})
    assert response.get_json()["images_unlinked"] == 1
    assert client.get(f"/imagehub/api/wells/{well_id}").status_code == 404
    image = client.get(f"/imagehub/api/images/{image_id}").get_json()
    assert image["well_id"] is None and image["match_status"] == "unmatched"


def test_migrations_can_run_twice(app):
    with app.app_context():
        db = get_db()
        try:
            with db.cursor() as cur:
                for _ in range(2):
                    for name in PLUGIN.sql_migrations:
                        with open(os.path.join(PLUGIN_DIR, name), encoding="utf-8") as fh:
                            cur.execute(fh.read())
        finally:
            db.rollback()


def test_the_old_query_role_is_removed_and_no_rows_are(app):
    """An install from before 002_drop_query_role.sql has the role imagehub_ro, with
    grants and policies. Run in a transaction that is rolled back."""
    tables = ("wells", "images", "annotations", "legends", "exports")
    with app.app_context():
        db = get_db()
        try:
            with db.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'imagehub_ro'")
                if cur.fetchone() is None:
                    cur.execute("CREATE ROLE imagehub_ro NOLOGIN")
                cur.execute("GRANT USAGE ON SCHEMA _fd TO imagehub_ro")
                for t in tables:
                    cur.execute(f"GRANT SELECT ON _fd.imagehub_{t} TO imagehub_ro")
                    cur.execute(f"DROP POLICY IF EXISTS imagehub_{t}_ro ON _fd.imagehub_{t}")
                    cur.execute(f"CREATE POLICY imagehub_{t}_ro ON _fd.imagehub_{t} "
                                "FOR SELECT TO imagehub_ro USING (true)")
                counts = []
                for t in tables:
                    cur.execute(f"SELECT count(*) FROM _fd.imagehub_{t}")
                    counts.append(cur.fetchone()[0])
                with open(os.path.join(PLUGIN_DIR, "sql/002_drop_query_role.sql"),
                          encoding="utf-8") as fh:
                    migration = fh.read()
                cur.execute(migration)
                cur.execute(migration)
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'imagehub_ro'")
                assert cur.fetchone() is None
                cur.execute("SELECT count(*) FROM pg_policies WHERE policyname LIKE 'imagehub_%_ro'")
                assert cur.fetchone()[0] == 0
                for t, before in zip(tables, counts):
                    cur.execute(f"SELECT count(*) FROM _fd.imagehub_{t}")
                    assert cur.fetchone()[0] == before, t
        finally:
            db.rollback()


def test_manifest_follows_the_contract():
    assert PLUGIN.name == "imagehub" and PLUGIN.table_prefix == "imagehub_"
    assert PLUGIN.nav["label"] == "Image hub"
    images, models = PLUGIN.storage_buckets
    assert images["id"] == "imagehub-images" and images["public"] is False
    assert {"image/jpeg", "image/png", "image/tiff", "application/json"} == images["mime_whitelist"]
    assert images["size_limit"] == 50 * 1024 * 1024
    # Model weights and their JSON sidecars; private, and room for ~30 MB files.
    assert models["id"] == "imagehub-models" and models["public"] is False
    assert {"application/octet-stream", "application/json"} == models["mime_whitelist"]
    assert models["size_limit"] == 64 * 1024 * 1024
    assert PLUGIN.sql_migrations[-1] == "sql/005_runs.sql"


def test_every_table_has_the_required_columns(app):
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT table_name, array_agg(column_name::text) FROM information_schema.columns "
                "WHERE table_schema = '_fd' AND table_name LIKE 'imagehub\\_%%' GROUP BY 1"
            )
            tables = dict(cur.fetchall())
        db.rollback()
    assert set(tables) == {
        "imagehub_wells", "imagehub_images", "imagehub_annotations", "imagehub_legends", "imagehub_exports",
        "imagehub_runs",
    }
    for table, columns in tables.items():
        assert {"id", "owner_id", "created_at", "updated_at"} <= set(columns), table


def _source_files():
    for folder, _, names in os.walk(PLUGIN_DIR):
        if "__pycache__" in folder or os.sep + "tests" in folder:
            continue
        for name in names:
            if name.endswith(".py"):
                yield os.path.join(folder, name)


def test_plugin_code_imports_only_the_kernel():
    pattern = re.compile(r"^\s*(?:from|import)\s+(src|config|app|plugins)\b", re.MULTILINE)
    for path in _source_files():
        with open(path, encoding="utf-8") as fh:
            assert not pattern.search(fh.read()), path


def test_plugin_code_does_not_read_the_environment_directly():
    for path in _source_files():
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        assert "os.getenv" not in text and "os.environ" not in text, path


def test_the_disk_is_only_opened_for_reading():
    for path in _source_files():
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        assert not re.search(r"ZipFile\([^)]*DISK_ROOT[^)]*[\"'][wax][\"']", text), path
    with open(os.path.join(PLUGIN_DIR, "ingest.py"), encoding="utf-8") as fh:
        assert 'ZipFile(path, "w"' not in fh.read()


def test_git_rules_block_real_data():
    with open(os.path.join(PLUGIN_DIR, ".gitignore"), encoding="utf-8") as fh:
        rules = fh.read()
    for pattern in ("*.xlsx", "*.json", "*.jpg", "*.tif", "*.csv", "*.zip", "*.fcs"):
        assert pattern in rules

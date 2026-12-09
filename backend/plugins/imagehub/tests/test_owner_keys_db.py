"""Two users load files of the same name (issue #29). Each gets sample rows, legends
and images of their own; neither changes the other's. Synthetic data only: one disk,
and the same workbook name for both users, B's with other values. Every row is
removed by owner afterwards."""
import contextlib
import io
import os
import uuid
import zipfile

import pytest
import requests
from openpyxl import load_workbook

from app import get_db
from config import supabase_extension
from kernel.env import get as env_get
from kernel.storage import signed_url
from plugins.imagehub import cli, config, export, ingest, routes as routes_module
from plugins.imagehub.helpers import browser_url
from plugins.imagehub.tests import synthetic
from plugins.imagehub.tests.synthetic import _ellipse, _via

SQL_DIR = os.path.join(os.path.dirname(__file__), "..", "sql")
DATASET_MIGRATION = os.path.join(SQL_DIR, "003_dataset.sql")
MIGRATION = os.path.join(SQL_DIR, "004_owner_keys.sql")
KEY_COLUMNS = (("wells", "source_workbook, source_sheet, source_row"),
               ("images", "source_zip, source_member"),
               ("legends", "source_workbook, source_sheet"))
NEW_KEYS = {"imagehub_wells_owner_source_key", "imagehub_images_owner_source_key",
            "imagehub_legends_owner_source_key"}
OLD_KEYS = {"imagehub_wells_dataset_source_key", "imagehub_images_dataset_source_key",
            "imagehub_legends_dataset_source_key"}


def _user(app, role, token):
    with app.app_context():
        email = f"imagehub-keys-{uuid.uuid4().hex[:10]}@test.com"
        user_id = str(supabase_extension.client.auth.admin.create_user({
            "email": email, "password": uuid.uuid4().hex, "email_confirm": True,
        }).user.id)
        db = get_db()
        with db.cursor() as cur:
            cur.execute("INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, %s) "
                        "ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role", (user_id, role))
        db.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = user_id
        session["email"] = email
    return {"id": user_id, "email": email, "client": client}


@pytest.fixture
def two(app, tmp_path, monkeypatch):
    token = uuid.uuid4().hex[:10]
    n = synthetic.names(token)
    disk = tmp_path / "disk"
    disk.mkdir()
    files = synthetic.make_disk(str(disk), token)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    book_a = synthetic.make_workbook(tmp_path / "a" / n["workbook"], token)
    book_b = synthetic.make_workbook(tmp_path / "b" / n["workbook"], token)
    # B's workbook of the same name: another tissue in row 2 and another legend text.
    book = load_workbook(book_b)
    book["EXP-A"]["F2"] = "BM"
    book["Legend"]["B3"] = "Share of live cells, B's wording"
    book.save(book_b)

    for module in (ingest, routes_module, cli):
        monkeypatch.setattr(module, "DISK_ROOT", str(disk))
    monkeypatch.setattr(cli, "REPORT_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(export, "EXPORT_DIR", str(tmp_path / "exports"))
    ds = synthetic.dataset(token)
    monkeypatch.setattr(config, "datasets", lambda: {ds.id: ds})
    monkeypatch.setenv("IMAGEHUB_DATASET", ds.id)

    users = {name: _user(app, role, token)
             for name, role in (("a", "curator"), ("b", "curator"), ("admin", "admin"))}

    def run(who, *args):
        result = app.test_cli_runner().invoke(
            args=["imagehub", *args, "--dataset", ds.id, "--as", users[who]["email"]])
        assert result.exit_code == 0, f"{args}: {result.output}\n{result.exception!r}"
        return result.output

    def load(who, book):
        run(who, "import-metadata", "--source", str(book), "--apply")
        return run(who, "catalog", "--apply")

    def rows(sql, *params):
        with app.app_context():
            db = get_db()
            with db.cursor() as cur:
                cur.execute(sql, params)
                found = cur.fetchall()
            db.rollback()
        return found

    yield {"app": app, "ds": ds, "names": n, "files": files, "users": users, "run": run,
           "load": load, "rows": rows, "books": {"a": book_a, "b": book_b}, "disk": disk}

    ids = [u["id"] for u in users.values()]
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            for table in ("exports", "annotations", "images", "wells", "legends"):
                cur.execute(f"DELETE FROM _fd.imagehub_{table} WHERE owner_id = ANY(%s::uuid[])", (ids,))
            cur.execute("DELETE FROM _fd.plugin_audit WHERE actor = ANY(%s::uuid[])", (ids,))
            cur.execute("DELETE FROM _fd.user_roles WHERE user_id = ANY(%s::uuid[])", (ids,))
        db.commit()
        for user_id in ids:
            supabase_extension.client.auth.admin.delete_user(user_id)


def _wells(two, who):
    return {(sheet, row): fields for sheet, row, fields in two["rows"](
        "SELECT source_sheet, source_row, fields FROM _fd.imagehub_wells "
        "WHERE dataset = %s AND owner_id = %s", two["ds"].id, two["users"][who]["id"])}


def _images(two, who):
    """{(zip, member): (well owner or None, fields)} of one user's images."""
    return {(z, m): (owner, fields) for z, m, owner, fields in two["rows"](
        "SELECT i.source_zip, i.source_member, w.owner_id::text, i.fields "
        "FROM _fd.imagehub_images i LEFT JOIN _fd.imagehub_wells w ON w.id = i.well_id "
        "WHERE i.dataset = %s AND i.owner_id = %s", two["ds"].id, two["users"][who]["id"])}


def _legend(two, who):
    return two["rows"]("SELECT rows FROM _fd.imagehub_legends WHERE dataset = %s AND owner_id = %s",
                       two["ds"].id, two["users"][who]["id"])


def test_a_second_user_with_the_same_files_gets_rows_of_their_own(two):
    two["load"]("a", two["books"]["a"])
    wells_a, images_a, legend_a = _wells(two, "a"), _images(two, "a"), _legend(two, "a")
    assert wells_a and images_a and len(legend_a) == 1

    two["load"]("b", two["books"]["b"])
    # A's rows are as they were: same values, same links.
    assert _wells(two, "a") == wells_a
    assert _images(two, "a") == images_a
    assert _legend(two, "a") == legend_a
    # B has the same number of rows, with B's own values.
    wells_b = _wells(two, "b")
    assert set(wells_b) == set(wells_a)
    assert wells_a[("EXP-A", 2)]["tissue"] == "PB" and wells_b[("EXP-A", 2)]["tissue"] == "BM"
    assert set(_images(two, "b")) == set(images_a)
    assert "B's wording" in str(_legend(two, "b")) and "B's wording" not in str(legend_a)


def test_images_are_linked_to_their_owners_own_sample_rows(two):
    two["load"]("a", two["books"]["a"])
    two["load"]("b", two["books"]["b"])
    for who in ("a", "b"):
        owners = {owner for owner, _ in _images(two, who).values() if owner}
        assert owners == {two["users"][who]["id"]}


def test_a_rerun_by_the_first_user_changes_nothing(two):
    two["load"]("a", two["books"]["a"])
    two["load"]("b", two["books"]["b"])
    again = two["load"]("a", two["books"]["a"])
    assert "'inserted'" not in again and "'updated'" not in again


def test_each_users_export_has_their_own_values_and_legend(two):
    two["load"]("a", two["books"]["a"])
    two["load"]("b", two["books"]["b"])
    experiment = two["names"]["experiment_a"]
    texts = {}
    for who in ("a", "b"):
        client = two["users"][who]["client"]
        response = client.post("/imagehub/api/export",
                               json={"filter": {"dataset": two["ds"].id, "experiment": experiment}})
        assert response.status_code == 201, response.get_json()
        download = client.get(response.get_json()["download_url"])
        with zipfile.ZipFile(io.BytesIO(download.data)) as archive:
            texts[who] = {name: archive.read(name).decode("utf-8", "replace")
                          for name in ("metadata.csv", "README.txt")}
    assert ",BM," not in texts["a"]["metadata.csv"] and ",BM," in texts["b"]["metadata.csv"]
    assert "Percentage of live cells" in texts["a"]["README.txt"]
    assert "B's wording" in texts["b"]["README.txt"] and "B's wording" not in texts["a"]["README.txt"]


def test_the_catalog_dry_run_without_as_says_whose_rows_it_matched(two):
    result = two["app"].test_cli_runner().invoke(
        args=["imagehub", "catalog", "--dataset", two["ds"].id])
    assert result.exit_code == 0, result.output
    assert "matched against every user's sample rows" in result.output


# ── The migrations: 003 and 004 run on every boot ────────────────────────────
#
# The plugin loader runs every file in sql_migrations on every boot, so 003 and 004
# must leave the same keys however often they run, in that order. Each test runs in
# one transaction that is rolled back.

@contextlib.contextmanager
def _rolled_back(two):
    with two["app"].app_context():
        db = get_db()
        try:
            with db.cursor() as cur:
                yield cur
        finally:
            db.rollback()


def _run(cur, *paths):
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            cur.execute(fh.read())


def _keys(cur):
    """Which of the old and new source keys exist."""
    cur.execute("SELECT conname FROM pg_constraint WHERE conname = ANY(%s)",
                (sorted(NEW_KEYS | OLD_KEYS),))
    return {r[0] for r in cur.fetchall()}


def _add_old_keys(cur):
    for table, columns in KEY_COLUMNS:
        cur.execute(f"ALTER TABLE _fd.imagehub_{table} ADD CONSTRAINT "
                    f"imagehub_{table}_dataset_source_key UNIQUE (dataset, {columns})")


def _drop_new_keys(cur):
    for table, _ in KEY_COLUMNS:
        cur.execute(f"ALTER TABLE _fd.imagehub_{table} DROP CONSTRAINT imagehub_{table}_owner_source_key")


def test_the_migration_turns_the_old_keys_into_the_new_and_can_run_again(two):
    """Put main's keys back, add a row, run 004 twice, check the keys and the row."""
    a = two["users"]["a"]["id"]
    with _rolled_back(two) as cur:
        _drop_new_keys(cur)
        _add_old_keys(cur)
        cur.execute("INSERT INTO _fd.imagehub_images (owner_id, dataset, match_status, fields, "
                    "source_zip, source_member, mime, original_name) VALUES "
                    "(%s, %s, 'unmatched', '{}', 'm.zip', 'x/old.tif', 'image/tiff', 'old.tif') "
                    "RETURNING id", (a, two["ds"].id))
        image_id = cur.fetchone()[0]
        _run(cur, MIGRATION, MIGRATION)
        keys = _keys(cur)
        cur.execute("SELECT source_member FROM _fd.imagehub_images WHERE id = %s", (image_id,))
        kept = cur.fetchone()
    assert keys == NEW_KEYS
    assert kept == ("x/old.tif",)


def test_two_boots_leave_only_the_owner_keys(two):
    """From main's keys: 003 → 004 (first boot), then 003 → 004 again (second boot).
    The second 003 must not add the old keys back next to the owner keys."""
    with _rolled_back(two) as cur:
        _drop_new_keys(cur)
        _add_old_keys(cur)
        _run(cur, DATASET_MIGRATION, MIGRATION)
        first = _keys(cur)
        _run(cur, DATASET_MIGRATION, MIGRATION)
        second = _keys(cur)
    assert first == NEW_KEYS
    assert second == NEW_KEYS


def test_a_database_with_both_keys_is_repaired(two):
    """The state a second boot left before the fix: old and owner keys both present.
    003 → 004 leaves only the owner keys."""
    with _rolled_back(two) as cur:
        _add_old_keys(cur)
        before = _keys(cur)
        _run(cur, DATASET_MIGRATION, MIGRATION)
        after = _keys(cur)
    assert before == NEW_KEYS | OLD_KEYS
    assert after == NEW_KEYS


def test_the_migrations_run_when_two_users_share_a_source_name(two):
    """A and B each have a sample row, legend and image from a workbook and zip of the
    same name, which only the owner keys allow. 003 → 004 runs without error, keeps
    every row and leaves only the owner keys."""
    ds = two["ds"].id
    owners = [two["users"][who]["id"] for who in ("a", "b")]
    with _rolled_back(two) as cur:
        for owner in owners:
            cur.execute("INSERT INTO _fd.imagehub_wells (owner_id, dataset, source_workbook, "
                        "source_sheet, source_row) VALUES (%s, %s, 'shared.xlsx', 'EXP', 2)",
                        (owner, ds))
            cur.execute("INSERT INTO _fd.imagehub_legends (owner_id, dataset, source_workbook, "
                        "source_sheet) VALUES (%s, %s, 'shared.xlsx', 'Legend')", (owner, ds))
            cur.execute("INSERT INTO _fd.imagehub_images (owner_id, dataset, source_zip, "
                        "source_member, original_name) VALUES "
                        "(%s, %s, 'shared.zip', 'x/shared.tif', 'shared.tif')", (owner, ds))
        _run(cur, DATASET_MIGRATION, MIGRATION)
        keys = _keys(cur)
        counts = {}
        for table, _ in KEY_COLUMNS:
            cur.execute(f"SELECT count(*) FROM _fd.imagehub_{table} "
                        "WHERE dataset = %s AND owner_id = ANY(%s::uuid[])", (ds, owners))
            counts[table] = cur.fetchone()[0]
    assert keys == NEW_KEYS
    assert counts == {"wells": 2, "images": 2, "legends": 2}


# ── import-via: the user's own images, dry run by default ────────────────────

def _annotations(two, who):
    """(image owner, file name) of each annotation of one user."""
    return sorted(two["rows"](
        "SELECT i.owner_id::text, i.original_name FROM _fd.imagehub_annotations a "
        "JOIN _fd.imagehub_images i ON i.id = a.image_id WHERE a.owner_id = %s",
        two["users"][who]["id"]))


def test_import_via_writes_nothing_without_apply(two):
    two["load"]("a", two["books"]["a"])
    annotated = two["files"]["annotated"]
    output = two["run"]("a", "import-via", "--member", two["files"]["via_aa"])
    assert f"would insert | {annotated}" in output
    assert "no_image_with_this_name | VID99999" in output
    assert "DRY RUN: nothing written." in output
    assert _annotations(two, "a") == []

    output = two["run"]("a", "import-via", "--member", two["files"]["via_aa"], "--apply")
    assert f"inserted | {annotated}" in output and "DRY RUN" not in output
    assert _annotations(two, "a") == [(two["users"]["a"]["id"], annotated)]
    output = two["run"]("a", "import-via", "--member", two["files"]["via_aa"])
    assert f"unchanged | {annotated}" in output


@pytest.mark.parametrize("who", ["b", "admin"])
def test_import_via_does_not_annotate_another_users_image(two, who):
    two["load"]("a", two["books"]["a"])
    output = two["run"](who, "import-via", "--member", two["files"]["via_aa"], "--apply")
    assert f"image_of_another_user | {two['files']['annotated']}" in output
    assert _annotations(two, who) == [] and _annotations(two, "a") == []


def test_two_users_annotate_their_own_image_of_the_same_name(two):
    two["load"]("a", two["books"]["a"])
    two["load"]("b", two["books"]["b"])
    for who in ("a", "b"):
        two["run"](who, "import-via", "--member", two["files"]["via_aa"], "--apply")
    for who in ("a", "b"):
        assert _annotations(two, who) == [(two["users"][who]["id"], two["files"]["annotated"])]


def _replace_member(zip_path, member, content):
    """Rewrite a zip with one member's content replaced, as on another user's disk."""
    with zipfile.ZipFile(zip_path) as zf:
        members = [(info.filename, zf.read(info.filename)) for info in zf.infolist()]
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name, data in members:
            zf.writestr(name, content if name == member else data)


def test_two_users_keep_their_own_copy_of_a_via_json_of_the_same_name(two):
    """import-via --upload-json by A and then by B, with a json of the same name and
    place but other content: each keeps their own stored json and rows."""
    member, annotated = two["files"]["via_aa"], two["files"]["annotated"]
    a, b = two["users"]["a"]["id"], two["users"]["b"]["id"]
    two["load"]("a", two["books"]["a"])
    two["load"]("b", two["books"]["b"])

    def stored(who):
        return two["rows"](
            "SELECT source_storage_path, regions, updated_at FROM _fd.imagehub_annotations "
            "WHERE owner_id = %s", two["users"][who]["id"])

    def bucket_text(path):
        with two["app"].test_request_context("/"):
            signed = signed_url(path, 60)
            response = requests.get(browser_url(signed, signed, env_get("SUPABASE_KEY")), timeout=60)
        response.raise_for_status()
        return response.content.decode("utf-8")

    paths = set()
    try:
        two["run"]("a", "import-via", "--member", member, "--apply", "--upload-json")
        (path_a, regions_a, updated_a), = stored("a")
        paths.add(path_a)
        json_a = bucket_text(path_a)

        size = len(synthetic.jpeg())
        json_b = _via([(annotated, size, [_ellipse(30, 30)])])
        _replace_member(two["disk"] / "Annotation.zip", member, json_b)
        two["run"]("b", "import-via", "--member", member, "--apply", "--upload-json")
        (path_b, regions_b, _), = stored("b")
        paths.add(path_b)

        assert path_a != path_b and a in path_a and b in path_b
        # A's rows and A's stored json are as they were.
        assert stored("a") == [(path_a, regions_a, updated_a)]
        assert bucket_text(path_a) == json_a
        assert bucket_text(path_b) == json_b
        assert regions_a != regions_b
    finally:
        with two["app"].app_context():
            assert ingest.delete_blobs(*paths)

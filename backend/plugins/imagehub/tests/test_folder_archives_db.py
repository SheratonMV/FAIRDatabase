"""A folder of loose images in the database: catalog --apply, upload and export
read the files from the folder as they do from a zip, and a folder that is gone
reads as "disk not connected". The invented leaf disc dataset (tests/leaf.py),
its photos as loose files. Synthetic data only; every row is removed by owner
afterwards.
"""
import copy
import csv
import io
import os
import shutil
import uuid
import zipfile

import pytest
import requests

from app import get_db
from config import supabase_extension
from plugins.imagehub import cli, config, export, ingest, routes as routes_module
from plugins.imagehub.tests import leaf

FOLDER = "leaf photos"


def _folder_dataset():
    raw = copy.deepcopy(leaf.dataset().raw)
    raw["images"]["archives"] = [{"folder": FOLDER, "folder_level": 1}]
    return config.Dataset(raw, "leaf discs in a folder")


@pytest.fixture
def world(app, tmp_path, monkeypatch):
    token = uuid.uuid4().hex[:10]
    disk = tmp_path / "disk"
    disk.mkdir()
    book = leaf.make_workbook(tmp_path / "leaves.xlsx")
    leaf.make_disk(str(disk))
    with zipfile.ZipFile(disk / "leaves.zip") as zf:
        zf.extractall(disk / FOLDER)
    os.remove(disk / "leaves.zip")

    for module in (ingest, routes_module, cli):
        monkeypatch.setattr(module, "DISK_ROOT", str(disk))
    monkeypatch.setattr(cli, "REPORT_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(export, "EXPORT_DIR", str(tmp_path / "exports"))
    monkeypatch.setenv("IMAGEHUB_PUBLIC_STORAGE_URL", "http://kong:8000")
    leaves = _folder_dataset()
    monkeypatch.setattr(config, "datasets", lambda: {leaves.id: leaves})
    monkeypatch.setenv("IMAGEHUB_DATASET", leaves.id)

    with app.app_context():
        email = f"imagehub-folder-{token}@test.com"
        user_id = str(supabase_extension.client.auth.admin.create_user({
            "email": email, "password": uuid.uuid4().hex, "email_confirm": True,
        }).user.id)
        db = get_db()
        with db.cursor() as cur:
            cur.execute("INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, 'admin') "
                        "ON CONFLICT (user_id) DO UPDATE SET role = 'admin'", (user_id,))
        db.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = user_id

    yield {"app": app, "client": client, "email": email, "user_id": user_id, "disk": disk,
           "book": str(book), "leaf": leaves, "tmp": tmp_path}

    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT storage_path, preview_path FROM _fd.imagehub_images WHERE owner_id = %s", (user_id,))
            blobs = {p for row in cur.fetchall() for p in row if p}
            for table in ("exports", "annotations", "images", "wells", "legends"):
                cur.execute(f"DELETE FROM _fd.imagehub_{table} WHERE owner_id = %s", (user_id,))
            cur.execute("DELETE FROM _fd.plugin_audit WHERE actor = %s", (user_id,))
            cur.execute("DELETE FROM _fd.user_roles WHERE user_id = %s", (user_id,))
        db.commit()
        ingest.delete_blobs(*blobs)
        supabase_extension.client.auth.admin.delete_user(user_id)


def _invoke(world, *args):
    return world["app"].test_cli_runner().invoke(args=["imagehub", *args])


def _run(world, *args):
    result = _invoke(world, *args)
    assert result.exit_code == 0, f"{args}: {result.output}\n{result.exception!r}"
    return result.output


def _as(world):
    return ("--as", world["email"])


def _rows(world, sql, *params):
    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        db.rollback()
    return rows


def _load(world):
    _run(world, "import-metadata", "--source", world["book"], "--apply", *_as(world))
    return _run(world, "catalog", "--apply", *_as(world))


def _photo(world, member):
    return (world["disk"] / FOLDER / member).read_bytes()


def _zip(output):
    return zipfile.ZipFile(output.strip().rsplit(": ", 1)[1])


def test_catalog_apply_from_a_folder(world):
    dry = _run(world, "catalog", *_as(world))
    assert "TOTAL images=17" in dry and "DRY RUN" in dry
    assert _rows(world, "SELECT count(*) FROM _fd.imagehub_images WHERE owner_id = %s", world["user_id"]) == [(0,)]

    output = _load(world)
    assert "APPLIED" in output and "'matched': 16" in output and "'unmatched': 1" in output
    rows = _rows(world, "SELECT source_zip, source_member, experiment, match_status, size_bytes "
                        "FROM _fd.imagehub_images WHERE owner_id = %s ORDER BY source_member",
                 world["user_id"])
    assert len(rows) == 17
    # The folder's path is the image's source_zip; the member is its path in the folder.
    assert {r[0] for r in rows} == {FOLDER} and {r[2] for r in rows} == {leaf.TRIAL}
    first = rows[0]
    assert first[1] == f"{leaf.TRIAL}/LEAF-0001_day01_bottom.png" and first[3] == "matched"
    assert first[4] == len(_photo(world, first[1]))
    assert "'inserted'" not in _run(world, "catalog", "--apply", *_as(world))


def test_upload_from_a_folder_by_command_and_api(world):
    _load(world)
    out = _run(world, "upload", *_as(world), "--group", leaf.TRIAL, "--field", "side=top", "--field", "day=1")
    assert "'uploaded': 5" in out

    (image_id, member), = _rows(
        world, "SELECT id::text, source_member FROM _fd.imagehub_images WHERE owner_id = %s "
               "AND storage_path IS NULL AND original_name = 'LEAF-0002_day03_bottom.png'", world["user_id"])
    client = world["client"]
    response = client.post("/imagehub/api/upload", json={"image_ids": [image_id]})
    assert response.get_json() == [{"id": image_id, "status": "uploaded"}]
    image = client.get(f"/imagehub/api/images/{image_id}").get_json()
    original = requests.get(image["url"], timeout=20)
    assert original.status_code == 200 and original.content == _photo(world, member)


def test_export_from_a_folder(world):
    _load(world)
    archive = _zip(_run(world, "export", *_as(world), "--species", "oak"))
    images = sorted(n for n in archive.namelist() if n.startswith("images/"))
    assert len(images) == 8 and "MISSING.txt" not in archive.namelist()
    for name in images:
        assert archive.read(name) == _photo(world, f"{leaf.TRIAL}/{name.rsplit('/', 1)[1]}")
    rows = list(csv.DictReader(io.StringIO(archive.read("metadata.csv").decode())))
    assert {(r["file_status"], r["source_zip"]) for r in rows} == {("included", FOLDER)}


def test_a_folder_that_is_gone_is_disk_not_connected(world):
    _load(world)
    client = world["client"]
    (uploaded,), (on_disk,) = _rows(
        world, "SELECT id::text FROM _fd.imagehub_images WHERE owner_id = %s "
               "AND original_name IN ('LEAF-0001_day01_top.png', 'LEAF-0002_day01_top.png') "
               "ORDER BY original_name", world["user_id"])
    assert client.post("/imagehub/api/upload", json={"image_ids": [uploaded]}).get_json()[0]["status"] == "uploaded"

    shutil.move(str(world["disk"] / FOLDER), str(world["tmp"] / "unplugged"))

    assert client.post("/imagehub/api/upload", json={"image_ids": [on_disk]}).get_json() == [
        {"id": on_disk, "status": "disk not connected"}]
    listed = {i["id"]: i["status"] for i in client.get(
        "/imagehub/api/images", query_string={"species": "oak", "side": "top"}).get_json()["images"]}
    assert listed[uploaded] == "in bucket" and listed[on_disk] == "disk not connected"
    assert client.get(f"/imagehub/api/images/{on_disk}").get_json()["status"] == "disk not connected"

    # The export takes the uploaded photo from the bucket and lists the others as missing.
    archive = _zip(_run(world, "export", *_as(world), "--species", "oak"))
    images = [n for n in archive.namelist() if n.startswith("images/")]
    assert [n.rsplit("/", 1)[1] for n in images] == ["LEAF-0001_day01_top.png"]
    assert archive.read(images[0]) == (world["tmp"] / "unplugged" / leaf.TRIAL / "LEAF-0001_day01_top.png").read_bytes()
    missing = archive.read("MISSING.txt").decode()
    assert missing.count("disk not connected") == 7 and f"\t{FOLDER}\t" in missing

"""flask imagehub run-start against the throwaway stack. Synthetic data only: a zip
with three small TIFFs, a fourth image that is only in the bucket, an image of a
second curator, and random bytes as model weights."""
import hashlib
import io
import json
import os
import uuid
import zipfile

import pytest
from PIL import Image

from app import get_db
from config import supabase_extension
from kernel.storage import delete_object
from plugins.imagehub import ingest, runs

from .test_ownership import _new_user

DATASET = "spheroid_example"
ZIP = "synthetic-runs.zip"
SIZES = {"VID1_A1_1_00d01h00m.tif": (32, 24), "VID1_A2_1_00d01h00m.tif": (40, 30),
         "VID1_A3_1_00d01h00m.tif": (16, 16)}
GT = [{"shape_attributes": {"name": "polygon", "all_points_x": [1, 9, 9],
                            "all_points_y": [1, 1, 9]}, "region_attributes": {}}]
OTHER = [{"shape_attributes": {"name": "ellipse", "cx": 5, "cy": 5, "rx": 2, "ry": 3},
          "region_attributes": {}}]


def _tiff(size):
    out = io.BytesIO()
    Image.new("L", size, 100).save(out, "TIFF")
    return out.getvalue()


def _email(cur, user_id):
    cur.execute("SELECT email FROM auth.users WHERE id = %s", (user_id,))
    return cur.fetchone()[0]


@pytest.fixture
def world(app, tmp_path, monkeypatch):
    disk = tmp_path / "disk"
    disk.mkdir()
    with zipfile.ZipFile(disk / ZIP, "w") as zf:
        for name, size in SIZES.items():
            zf.writestr(f"Exp/{name}", _tiff(size))
        zf.writestr("Exp/b-only.tif", _tiff((8, 8)))
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(ingest, "DISK_ROOT", str(disk))
    monkeypatch.setattr(runs, "RUN_DIR", str(uploads / "imagehub-runs"))

    group = f"runs-{uuid.uuid4().hex[:10]}"
    a_id, _ = _new_user(app, "curator")
    b_id, _ = _new_user(app, "curator")
    admin_id, _ = _new_user(app, "admin")
    accessor_id, _ = _new_user(app, "accessor")
    weights = os.urandom(2048)
    with app.app_context():
        db = get_db()
        images = {}
        with db.cursor() as cur:
            emails = {k: _email(cur, v) for k, v in
                      {"a": a_id, "b": b_id, "admin": admin_id, "accessor": accessor_id}.items()}
            rows = [(a_id, ZIP, f"Exp/{name}", None, name) for name in SIZES]
            rows.append((a_id, "gone.zip", "Exp/VID1_B1_1_00d01h00m.tif",
                         "imagehub-images/x/bucket-only.tif", "VID1_B1_1_00d01h00m.tif"))
            rows.append((b_id, ZIP, "Exp/b-only.tif", None, "b-only.tif"))
            for owner, zip_name, member, storage_path, name in rows:
                cur.execute(
                    "INSERT INTO _fd.imagehub_images (owner_id, dataset, match_status, experiment, "
                    "fields, source_zip, source_member, storage_path, mime, original_name) "
                    "VALUES (%s, %s, 'unmatched', %s, '{}', %s, %s, %s, 'image/tiff', %s) "
                    "RETURNING id",
                    (owner, DATASET, group, zip_name, member, storage_path, name),
                )
                images[name] = str(cur.fetchone()[0])
            names = list(SIZES)
            annotations = [(names[0], "GT", GT, "gt-1.json"), (names[1], "GT", GT, "gt-1.json"),
                           (names[1], "GT", OTHER, "gt-2.json"), (names[2], "XX", OTHER, "xx.json")]
            for name, label, regions, source in annotations:
                cur.execute(
                    "INSERT INTO _fd.imagehub_annotations (owner_id, image_id, annotator_label, "
                    "regions, source_file) VALUES (%s, %s, %s, %s::jsonb, %s)",
                    (a_id, images[name], label, json.dumps(regions), source),
                )
        db.commit()
        model = runs.add_model(weights, "organoid", apply=True)
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"diameter": 30, "flow_threshold": 0.4}))

    def cli(*args, who="a"):
        return app.test_cli_runner().invoke(args=[
            "imagehub", "run-start", "--dataset", DATASET, "--as", emails[who],
            "--model", model["sha256"], "--params", str(params), "--experiment", group, *args,
        ])

    def run_rows():
        with app.app_context():
            db = get_db()
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, owner_id, status, n_images, selection, parameters, model_name, "
                    "weights_sha256, weights_path, code_commit, finished_at, tool "
                    "FROM _fd.imagehub_runs WHERE dataset = %s AND selection -> 'filter' ->> "
                    "'experiment' = %s ORDER BY started_at", (DATASET, group),
                )
                columns = [d[0] for d in cur.description]
                rows = [dict(zip(columns, r)) for r in cur.fetchall()]
            db.rollback()
        return rows

    yield {"cli": cli, "runs": run_rows, "app": app, "images": images, "sha": model["sha256"],
           "weights": weights, "uploads": uploads, "params": params, "tmp": tmp_path,
           "ids": {"a": a_id, "b": b_id, "admin": admin_id}, "group": group}

    ids = [a_id, b_id, admin_id, accessor_id]
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("DELETE FROM _fd.imagehub_runs WHERE owner_id = ANY(%s::uuid[])", (ids,))
            cur.execute("DELETE FROM _fd.imagehub_images WHERE owner_id = ANY(%s::uuid[])", (ids,))
            cur.execute("DELETE FROM _fd.plugin_audit WHERE actor = ANY(%s::uuid[])", (ids,))
            cur.execute("DELETE FROM _fd.user_roles WHERE user_id = ANY(%s::uuid[])", (ids,))
        db.commit()
        delete_object(model["weights_path"])
        delete_object(model["sidecar_path"])
        for user_id in ids:
            supabase_extension.client.auth.admin.delete_user(user_id)


def _manifest(folder):
    with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _folder(result):
    return next(line.split(": ", 1)[1] for line in result.output.splitlines()
                if line.startswith("folder: "))


def test_dry_run_counts_and_writes_nothing(world):
    result = world["cli"]()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert "skipped | VID1_B1_1_00d01h00m.tif | in the bucket only: the disk is not connected" in lines
    assert any(line.startswith("would start | 3 images | 1 skipped | model organoid") for line in lines)
    assert "DRY RUN: nothing written." in lines
    assert world["runs"]() == []
    assert not (world["uploads"] / "imagehub-runs").exists()


def test_apply_records_the_run_and_writes_its_folder(world):
    result = world["cli"]("--apply")
    assert result.exit_code == 0, result.output
    (run,) = world["runs"]()
    names = list(SIZES)
    image_ids = [world["images"][n] for n in names]
    assert run["status"] == "running" and run["finished_at"] is None
    assert run["owner_id"] and str(run["owner_id"]) == world["ids"]["a"]
    assert run["tool"] == "cellpose" and run["n_images"] == 3
    assert run["model_name"] == "organoid" and run["weights_sha256"] == world["sha"]
    assert run["weights_path"] == f"imagehub-models/models/{world['sha']}_organoid"
    assert run["parameters"] == {"diameter": 30, "flow_threshold": 0.4}
    assert run["selection"]["image_ids"] == image_ids
    assert run["selection"]["filter"] == {"experiment": world["group"]}
    assert run["selection"]["ground_truth_label"] is None
    assert [s["original_name"] for s in run["selection"]["skipped"]] == ["VID1_B1_1_00d01h00m.tif"]
    assert run["code_commit"] is None or len(run["code_commit"]) == 40  # no .git in the image

    folder = _folder(result)
    assert os.path.basename(folder) == str(run["id"])
    assert sorted(os.listdir(folder)) == ["manifest.json", "organoid"]
    with open(os.path.join(folder, "organoid"), "rb") as fh:
        assert hashlib.sha256(fh.read()).hexdigest() == world["sha"]
    manifest = _manifest(folder)
    assert manifest["format"] == "imagehub-run/1" and manifest["run_id"] == str(run["id"])
    assert manifest["dataset"] == DATASET and manifest["tool"] == "cellpose"
    assert manifest["parameters"] == run["parameters"]
    assert manifest["weights"] == {"sha256": world["sha"], "file": "organoid", "name": "organoid"}
    assert manifest["ground_truth_label"] is None and manifest["nested_separator"] == "!/"
    assert manifest["images"] == [
        {"image_id": world["images"][n], "source_zip": ZIP, "source_member": f"Exp/{n}",
         "width": SIZES[n][0], "height": SIZES[n][1]} for n in names
    ]
    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT after_state FROM _fd.plugin_audit WHERE resource = 'imagehub_runs' "
                        "AND action = 'start' AND actor = %s", (world["ids"]["a"],))
            (after,) = cur.fetchone()
        db.rollback()
    assert after["id"] == str(run["id"]) and after["n_images"] == 3


def test_ground_truth_puts_one_annotators_regions_in_the_manifest(world):
    result = world["cli"]("--ground-truth", "GT", "--apply")
    assert result.exit_code == 0, result.output
    manifest = _manifest(_folder(result))
    assert manifest["ground_truth_label"] == "GT"
    by_name = {i["source_member"].split("/")[-1]: i for i in manifest["images"]}
    names = list(SIZES)
    assert by_name[names[0]]["ground_truth"] == GT
    assert by_name[names[1]]["ground_truth"] == GT + OTHER   # both of GT's files, in order
    assert by_name[names[2]]["ground_truth"] is None         # only XX annotated this one
    assert world["runs"]()[0]["selection"]["ground_truth_label"] == "GT"


def test_ground_truth_from_an_annotator_with_no_regions_is_refused(world):
    result = world["cli"]("--ground-truth", "nobody", "--apply")
    assert result.exit_code != 0 and "no image in this selection has annotations by" in result.output
    assert world["runs"]() == []


def test_a_matching_run_is_refused_only_while_it_is_running(world):
    first = world["cli"]("--apply")
    assert first.exit_code == 0, first.output
    (run,) = world["runs"]()
    again = world["cli"]("--apply")
    assert again.exit_code != 0 and f"run {run['id']}" in again.output
    assert "still running" in again.output
    dry = world["cli"]()
    assert f"note: run {run['id']}" in dry.output

    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("UPDATE _fd.imagehub_runs SET status = 'failed', finished_at = now() "
                        "WHERE id = %s", (run["id"],))
        db.commit()
    rerun = world["cli"]("--apply")                          # a deliberate rerun
    assert rerun.exit_code == 0, rerun.output
    rows = world["runs"]()
    assert [r["status"] for r in rows] == ["failed", "running"]
    assert rows[0]["selection"]["image_ids"] == rows[1]["selection"]["image_ids"]


def test_other_parameters_make_another_run(world):
    assert world["cli"]("--apply").exit_code == 0
    world["params"].write_text(json.dumps({"diameter": 45}))
    assert world["cli"]("--apply").exit_code == 0
    assert [r["status"] for r in world["runs"]()] == ["running", "running"]


def test_a_curator_cannot_run_on_someone_elses_images(world):
    # b's filter on a's group finds only b's own image there.
    result = world["cli"]("--apply", who="b")
    assert result.exit_code == 0, result.output
    (run,) = world["runs"]()
    assert run["selection"]["image_ids"] == [world["images"]["b-only.tif"]]


def test_an_admin_can_run_on_everyones_images(world):
    result = world["cli"]("--apply", who="admin")
    assert result.exit_code == 0, result.output
    (run,) = world["runs"]()
    assert str(run["owner_id"]) == world["ids"]["admin"]
    assert world["images"]["b-only.tif"] in run["selection"]["image_ids"]
    assert run["n_images"] == 4


def test_an_accessor_cannot_start_a_run(world):
    result = world["cli"]("--apply", who="accessor")
    assert result.exit_code != 0 and "needs admin or curator" in str(result.exception)
    assert world["runs"]() == []


@pytest.mark.parametrize("model, message", [
    ("0" * 64, "no model with sha256"),
    ("not-a-sha", "is not a sha256"),
])
def test_an_unknown_model_is_refused(world, model, message):
    result = world["cli"]("--model", model, "--apply")   # the last --model wins
    assert result.exit_code != 0 and message in result.output
    assert world["runs"]() == []


@pytest.mark.parametrize("tool", ["Cellpose", "../up", "cellpose\n"])
def test_a_tool_name_that_is_not_plain_is_refused(world, tool):
    result = world["cli"]("--tool", tool, "--apply")
    assert result.exit_code != 0 and "use lowercase letters" in result.output
    assert world["runs"]() == []


@pytest.mark.parametrize("name", ["../up", "organoid\n", None])
def test_a_sidecar_with_an_unsafe_name_is_refused(world, monkeypatch, name):
    with world["app"].app_context():
        sidecar = runs.find_model(world["sha"])
    monkeypatch.setattr(runs, "find_model", lambda sha256: {**sidecar, "name": name})
    result = world["cli"]("--apply")
    assert result.exit_code != 0 and "model name" in result.output, result.output
    assert world["runs"]() == [] and not os.path.exists(runs.RUN_DIR)


@pytest.mark.parametrize("content", ["[1, 2]", "not json"])
def test_parameters_must_be_a_json_object(world, content):
    world["params"].write_text(content)
    result = world["cli"]("--apply")
    assert result.exit_code != 0
    assert "must be a JSON object" in result.output or "is not JSON" in result.output
    assert world["runs"]() == []


def test_a_selection_over_the_limit_is_refused(world):
    result = world["cli"]("--max-images", "2", "--apply")
    assert result.exit_code != 0 and "over the limit of 2" in result.output
    assert world["runs"]() == []


def test_a_selection_with_nothing_on_the_disk_is_refused(world, monkeypatch):
    monkeypatch.setattr(ingest, "DISK_ROOT", str(world["tmp"] / "unplugged"))
    result = world["cli"]("--apply")
    assert result.exit_code != 0 and "none of the 4 images is on the disk" in result.output
    assert world["runs"]() == []


def test_an_unknown_filter_is_refused(world):
    result = world["cli"]("--colour", "red")
    assert result.exit_code != 0 and "unknown option --colour" in result.output


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() != 0, reason="chown needs root")
def test_the_run_folder_belongs_to_the_owner_of_uploads(world):
    os.chown(world["uploads"], 4321, 4321)       # as uid 1000 owns uploads/ on the host
    result = world["cli"]("--apply")
    assert result.exit_code == 0, result.output
    folder = _folder(result)
    for path in (os.path.dirname(folder), folder, *(os.path.join(folder, f) for f in os.listdir(folder))):
        assert (os.stat(path).st_uid, os.stat(path).st_gid) == (4321, 4321), path


def test_build_manifest_has_the_documented_keys():
    manifest = runs.build_manifest("r", "d", "cellpose", {"a": 1},
                                   {"sha256": "s", "file": "f", "name": "n"}, [], None)
    assert list(manifest) == ["format", "run_id", "dataset", "tool", "parameters", "weights",
                              "ground_truth_label", "nested_separator", "images"]
    assert manifest["format"] == "imagehub-run/1"

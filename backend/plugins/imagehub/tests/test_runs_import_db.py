"""flask imagehub run-import against the throwaway stack, on the synthetic world of
test_runs_start_db: a run is started for real, results.json is written by hand."""
import copy
import json
import os
import shutil

import pytest

from app import get_db

from .test_runs_start_db import world  # noqa: F401 (fixture)

SQUARE = {"shape_attributes": {"name": "polygon", "all_points_x": [2, 10, 10, 2],
                               "all_points_y": [2, 2, 10, 10]}, "region_attributes": {}}
TRIANGLE = {"shape_attributes": {"name": "polygon", "all_points_x": [12, 20, 16],
                                 "all_points_y": [12, 12, 18]}, "region_attributes": {}}


def _start(world, *args):  # noqa: F811
    result = world["cli"](*args, "--apply")
    assert result.exit_code == 0, result.output
    folder = next(l.split(": ", 1)[1] for l in result.output.splitlines() if l.startswith("folder: "))
    with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as fh:
        return folder, json.load(fh)


def _results(manifest, *, metrics=True):
    regions = copy.deepcopy([[SQUARE, TRIANGLE], [SQUARE], []])   # tests break them in place
    images = []
    for entry, found in zip(manifest["images"], regions):
        image = {"image_id": entry["image_id"], "regions": found, "n_objects": len(found),
                 "mask_sha256": "c" * 64}
        if metrics:
            n_true = len(entry.get("ground_truth") or [])
            image["metrics"] = {"precision": 0.5 if found else 0.0, "recall": 1.0 if n_true else 0.0,
                                "f1": 0.667 if found and n_true else 0.0, "n_true": n_true,
                                "n_pred": len(found), "iou_threshold": 0.5}
        images.append(image)
    results = {
        "format": "imagehub-results/1", "run_id": manifest["run_id"], "status": "done",
        "tool_version": "cellpose 3.1.1", "code_commit": "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b",
        "environment": {"python": "3.11.9", "torch": "2.5.1", "gpu": None},
        "timings": {"total_seconds": 12.5},
        "images": images,
    }
    if metrics:
        results["summary"] = {"precision": 0.5, "recall": 1.0, "f1": 0.667, "n_true": 3,
                              "n_pred": 3, "n_images": 3, "iou_threshold": 0.5}
    return results


def _write(folder, results):
    with open(os.path.join(folder, "results.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh)


def _import(world, folder, *args, who="a"):  # noqa: F811
    emails = world["emails"]
    return world["app"].test_cli_runner().invoke(
        args=["imagehub", "run-import", folder, "--as", emails[who], *args])


def _annotations(world, run_id):  # noqa: F811
    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT image_id::text, owner_id::text, annotator_label, source, regions, "
                "source_file, run_id::text, updated_at FROM _fd.imagehub_annotations "
                "WHERE run_id = %s ORDER BY image_id", (run_id,))
            columns = [d[0] for d in cur.description]
            rows = [dict(zip(columns, r)) for r in cur.fetchall()]
        db.rollback()
    return rows


def _run(world, run_id):  # noqa: F811
    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT status, tool_version, environment, code_commit, metrics, "
                        "finished_at FROM _fd.imagehub_runs WHERE id = %s", (run_id,))
            columns = [d[0] for d in cur.description]
            row = dict(zip(columns, cur.fetchone()))
        db.rollback()
    return row


@pytest.fixture
def emails(world):  # noqa: F811
    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT id::text, email FROM auth.users WHERE id = ANY(%s::uuid[])",
                        (list(world["ids"].values()),))
            by_id = dict(cur.fetchall())
        db.rollback()
    world["emails"] = {k: by_id[v] for k, v in world["ids"].items()}
    return world


def test_dry_run_checks_everything_and_writes_nothing(emails):
    folder, manifest = _start(emails, "--ground-truth", "GT")
    _write(folder, _results(manifest))
    result = _import(emails, folder)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert "would write | VID1_A1_1_00d01h00m.tif | 2 objects | f1 0.667" in lines
    assert "would write | VID1_A2_1_00d01h00m.tif | 1 object | f1 0.667" in lines
    assert "would write | VID1_A3_1_00d01h00m.tif | 0 objects | f1 0.000" in lines
    assert any(l.startswith("summary | precision 0.5, recall 1.0, f1 0.667") for l in lines)
    assert "DRY RUN: nothing written." in lines
    assert _annotations(emails, manifest["run_id"]) == []
    assert _run(emails, manifest["run_id"])["status"] == "running"


def test_apply_writes_the_annotations_and_closes_the_run(emails):
    folder, manifest = _start(emails, "--ground-truth", "GT")
    results = _results(manifest)
    _write(folder, results)
    result = _import(emails, folder, "--apply")
    assert result.exit_code == 0, result.output
    run_id = manifest["run_id"]
    assert f"imported | run {run_id} | done | 3 images | label run-{run_id[:8]}" in result.output

    rows = _annotations(emails, run_id)
    assert len(rows) == 3
    by_image = {r["image_id"]: r for r in rows}
    for image in results["images"]:
        row = by_image[image["image_id"]]
        assert row["regions"] == image["regions"]
        assert row["annotator_label"] == f"run-{run_id[:8]}" and row["source"] == "cellpose"
        assert row["source_file"] == f"run:{run_id}" and row["run_id"] == run_id
        assert row["owner_id"] == emails["ids"]["a"]

    run = _run(emails, run_id)
    assert run["status"] == "done" and run["finished_at"] is not None
    assert run["tool_version"] == "cellpose 3.1.1"
    assert run["environment"] == results["environment"]
    assert run["code_commit"] == results["code_commit"]       # the image cannot tell
    metrics = run["metrics"]
    assert metrics["summary"] == results["summary"]
    assert metrics["timings"] == {"total_seconds": 12.5}
    assert metrics["n_objects"] == 3 and metrics["missing_image_ids"] == []
    first = results["images"][0]
    assert metrics["images"][first["image_id"]] == {
        "n_objects": 2, "mask_sha256": "c" * 64, "metrics": first["metrics"]}

    with emails["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT after_state FROM _fd.plugin_audit WHERE resource = 'imagehub_runs' "
                        "AND action = 'import' AND actor = %s", (emails["ids"]["a"],))
            (after,) = cur.fetchone()
        db.rollback()
    assert after == {"id": run_id, "status": "done", "inserted": 3}


def test_importing_again_changes_nothing(emails):
    folder, manifest = _start(emails)
    _write(folder, _results(manifest, metrics=False))
    assert _import(emails, folder, "--apply").exit_code == 0
    before = (_annotations(emails, manifest["run_id"]), _run(emails, manifest["run_id"]))
    again = _import(emails, folder, "--apply")
    assert again.exit_code == 0, again.output
    assert "is done already" in again.output and "nothing to do" in again.output
    assert (_annotations(emails, manifest["run_id"]), _run(emails, manifest["run_id"])) == before


def test_images_without_a_result_are_listed(emails):
    folder, manifest = _start(emails)
    results = _results(manifest, metrics=False)
    left_out = results["images"].pop()["image_id"]
    _write(folder, results)
    result = _import(emails, folder, "--apply")
    assert result.exit_code == 0, result.output
    assert f"no result | {left_out}" in result.output.splitlines()
    assert _run(emails, manifest["run_id"])["metrics"]["missing_image_ids"] == [left_out]
    assert len(_annotations(emails, manifest["run_id"])) == 2


def test_a_failed_run_is_closed_with_its_error(emails):
    folder, manifest = _start(emails)
    _write(folder, {"format": "imagehub-results/1", "run_id": manifest["run_id"],
                    "status": "failed", "error": "CUDA out of memory", "images": []})
    result = _import(emails, folder, "--apply")
    assert result.exit_code == 0, result.output
    run = _run(emails, manifest["run_id"])
    assert run["status"] == "failed" and run["finished_at"] is not None
    assert run["metrics"]["error"] == "CUDA out of memory"
    assert _annotations(emails, manifest["run_id"]) == []


def _break(results, how, world):  # noqa: F811
    first = results["images"][0]
    if how == "format":
        results["format"] = "imagehub-results/2"
    elif how == "other_image":
        first["image_id"] = world["images"]["b-only.tif"]
    elif how == "twice":
        results["images"].append(copy.deepcopy(first))
    elif how == "ellipse":
        first["regions"][0] = {"shape_attributes": {"name": "ellipse", "cx": 1, "cy": 1, "rx": 1,
                                                    "ry": 1}, "region_attributes": {}}
    elif how == "two_points":
        first["regions"][0]["shape_attributes"]["all_points_x"] = [1, 2]
        first["regions"][0]["shape_attributes"]["all_points_y"] = [1, 2]
    elif how == "n_objects":
        first["n_objects"] = 5
    elif how == "f1_over_1":
        first["metrics"]["f1"] = 1.5
    elif how == "n_pred":
        first["metrics"]["n_pred"] = 9
    elif how == "unknown_metric":
        first["metrics"]["accuracy"] = 0.9
    elif how == "iou":
        first["metrics"]["iou_threshold"] = 0.75
    elif how == "mask":
        first["mask_sha256"] = "xyz"
    elif how == "mask_newline":
        first["mask_sha256"] = "c" * 64 + "\n"
    elif how == "no_version":
        del results["tool_version"]
    elif how == "status":
        results["status"] = "running"
    elif how == "summary":
        results["summary"]["n_images"] = -1
    return results


@pytest.mark.parametrize("how, message", [
    ("format", "format must be 'imagehub-results/1'"),
    ("other_image", "is not an image of this run"),
    ("twice", "appears twice"),
    ("ellipse", "must be a VIA polygon region"),
    ("two_points", "at least 3 points"),
    ("n_objects", "n_objects: must equal the number of regions"),
    ("f1_over_1", "metrics.f1: must be a number from 0 to 1"),
    ("n_pred", "metrics.n_pred: must equal the number of regions"),
    ("unknown_metric", "unknown keys ['accuracy']"),
    ("iou", "iou_threshold: must be 0.5"),
    ("mask", "mask_sha256: must be a sha256 or null"),
    ("mask_newline", "mask_sha256: must be a sha256 or null"),
    ("no_version", "tool_version: a done run needs"),
    ("status", "status: must be one of"),
    ("summary", "summary.n_images: must be a whole number"),
])
def test_a_wrong_results_file_writes_nothing(emails, how, message):
    folder, manifest = _start(emails, "--ground-truth", "GT")
    _write(folder, _break(_results(manifest), how, emails))
    result = _import(emails, folder, "--apply")
    assert result.exit_code != 0 and message in result.output, result.output
    assert _annotations(emails, manifest["run_id"]) == []
    assert _run(emails, manifest["run_id"])["status"] == "running"


def test_metrics_need_a_run_with_ground_truth(emails):
    folder, manifest = _start(emails)
    _write(folder, _results(manifest))           # metrics, but the run has no ground truth
    result = _import(emails, folder, "--apply")
    assert result.exit_code != 0
    assert "this run has no ground truth to score against" in result.output


def test_another_curator_cannot_import_the_run(emails):
    folder, manifest = _start(emails)
    _write(folder, _results(manifest, metrics=False))
    result = _import(emails, folder, "--apply", who="b")
    assert result.exit_code != 0 and "belongs to someone else" in result.output
    assert _annotations(emails, manifest["run_id"]) == []


def test_an_admin_can_import_and_the_run_owner_keeps_the_annotations(emails):
    folder, manifest = _start(emails)
    _write(folder, _results(manifest, metrics=False))
    result = _import(emails, folder, "--apply", who="admin")
    assert result.exit_code == 0, result.output
    owners = {r["owner_id"] for r in _annotations(emails, manifest["run_id"])}
    assert owners == {emails["ids"]["a"]}


def test_an_image_deleted_since_the_start_is_refused(emails):
    folder, manifest = _start(emails)
    _write(folder, _results(manifest, metrics=False))
    with emails["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("DELETE FROM _fd.imagehub_images WHERE id = %s",
                        (manifest["images"][0]["image_id"],))
        db.commit()
    result = _import(emails, folder, "--apply")
    assert result.exit_code != 0 and "were deleted since it started" in result.output
    assert _run(emails, manifest["run_id"])["status"] == "running"


def test_a_folder_without_results_is_refused(emails):
    folder, _ = _start(emails)
    result = _import(emails, folder)
    assert result.exit_code != 0 and "no results.json" in result.output


def test_results_must_sit_in_their_own_run_folder(emails):
    folder, manifest = _start(emails)
    _write(folder, _results(manifest, metrics=False))
    elsewhere = os.path.join(emails["tmp"], "copied")
    shutil.copytree(folder, elsewhere)
    result = _import(emails, elsewhere, "--apply")
    assert result.exit_code != 0 and "run_id must be the run folder's name" in result.output


def test_a_results_file_that_is_not_json_is_refused(emails):
    folder, _ = _start(emails)
    with open(os.path.join(folder, "results.json"), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    result = _import(emails, folder)
    assert result.exit_code != 0 and "is not JSON" in result.output

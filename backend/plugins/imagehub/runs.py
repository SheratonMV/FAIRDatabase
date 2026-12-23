"""Analysis runs: model weights in the bucket, and runs of an external tool.

The tool (such as Cellpose) runs outside FAIRDatabase. imagehub keeps the model
weights, writes a run folder that says what to run on, and records the run. It
computes nothing itself.

Model weights are content-addressed in the bucket ``imagehub-models``:

- ``models/<sha256>_<name>``: the weight file, as uploaded;
- ``models/<sha256>.json``: its sidecar (format ``imagehub-model/1``) with the
  name, the weight file's key, size, source URL and licence. It is keyed on the
  sha256 alone, so a run can find a model from its sha256: the storage helpers
  of the kernel cannot list a bucket. It is written last, so a model counts as
  present only when both files are there.

A run starts with ``start_run``: it records the run (status running) and writes a
run folder ``uploads/imagehub-runs/<run id>/`` with ``manifest.json`` (format
``imagehub-run/1``) and a copy of the weights. The folder is under ``uploads/``,
which the Flask container and the host both see, and it is handed to the owner
of ``uploads/``, so a tool on the host can write its results next to it.
"""
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import uuid
import zipfile

import requests
from PIL import Image, UnidentifiedImageError

from kernel.storage import signed_url, upload_stream

from . import ingest
from .export import ImageReader, bucket_bytes, select_export_images

MODELS_BUCKET = "imagehub-models"
MODEL_FORMAT = "imagehub-model/1"
WEIGHTS_MIME = "application/octet-stream"
MAX_WEIGHTS_BYTES = 64 * 1024 * 1024  # the bucket's size_limit
# Used with re.fullmatch: "$" with match would let a trailing newline through.
SHA256 = r"[0-9a-f]{64}"
# Becomes part of a bucket key and a file name in the run folder.
MODEL_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"


class RunError(Exception):
    """A request that cannot be done; the message is for the user."""


def sha256_bytes(content):
    return hashlib.sha256(content).hexdigest()


def model_keys(sha256, name):
    """``(weights key, sidecar key)`` in the models bucket."""
    return f"models/{sha256}_{name}", f"models/{sha256}.json"


def check_model_name(name):
    if not re.fullmatch(MODEL_NAME, name or ""):
        raise RunError(
            f"model name {name!r}: use letters, digits, '.', '_' or '-' (at most 100), "
            "starting with a letter or digit"
        )


def check_sha256(sha256):
    if not re.fullmatch(SHA256, sha256 or ""):
        raise RunError(f"{sha256!r} is not a sha256 (64 lowercase hex characters)")


def find_model(sha256):
    """The sidecar of a model in the bucket, or None when it is not there."""
    check_sha256(sha256)
    _, sidecar_key = model_keys(sha256, "x")
    path = f"{MODELS_BUCKET}/{sidecar_key}"
    if signed_url(path, 60) is None:
        return None
    try:
        sidecar = json.loads(bucket_bytes(path))
    except (requests.RequestException, TypeError, ValueError) as exc:
        raise RunError(f"the sidecar {path} cannot be read: {exc}") from None
    if sidecar.get("format") != MODEL_FORMAT or sidecar.get("sha256") != sha256:
        raise RunError(f"the sidecar {path} is not an {MODEL_FORMAT} file for this sha256")
    return sidecar


def model_weights(sidecar):
    """The weight bytes of a model, checked against its sha256."""
    try:
        content = bucket_bytes(sidecar["weights_path"])
    except (requests.RequestException, TypeError) as exc:
        raise RunError(f"the weights {sidecar['weights_path']} cannot be read: {exc}") from None
    if sha256_bytes(content) != sidecar["sha256"]:
        raise RunError(f"the weights {sidecar['weights_path']} do not match their sha256")
    return content


def add_model(content, name, *, source_url=None, licence=None, actor=None, apply=False):
    """Put weights and their sidecar in the bucket, unless the sha256 is there.

    Returns ``{"status", "sha256", "name", "weights_path", "sidecar_path",
    "size_bytes"}``; status is ``exists`` (nothing written, even with a new name:
    the same bytes are the same model), ``would add`` (dry run) or ``added``.
    """
    check_model_name(name)
    if not content:
        raise RunError("the weight file is empty")
    if len(content) > MAX_WEIGHTS_BYTES:
        raise RunError(
            f"the weight file is {len(content) / 1048576:.1f} MB, over the bucket's "
            f"limit of {MAX_WEIGHTS_BYTES // 1048576} MB"
        )
    sha256 = sha256_bytes(content)
    existing = find_model(sha256)
    if existing:
        return {
            "status": "exists", "sha256": sha256, "name": existing["name"],
            "weights_path": existing["weights_path"],
            "sidecar_path": f"{MODELS_BUCKET}/{model_keys(sha256, name)[1]}",
            "size_bytes": existing.get("size_bytes"),
        }
    weights_key, sidecar_key = model_keys(sha256, name)
    result = {
        "status": "would add", "sha256": sha256, "name": name,
        "weights_path": f"{MODELS_BUCKET}/{weights_key}",
        "sidecar_path": f"{MODELS_BUCKET}/{sidecar_key}",
        "size_bytes": len(content),
    }
    if not apply:
        return result
    weights_path = upload_stream(MODELS_BUCKET, weights_key, content, WEIGHTS_MIME, upsert=True)
    sidecar = {
        "format": MODEL_FORMAT,
        "sha256": sha256,
        "name": name,
        "weights_path": weights_path,
        "size_bytes": len(content),
        "source_url": source_url,
        "licence": licence,
        "added_by": actor,
        "added_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    upload_stream(MODELS_BUCKET, sidecar_key, json.dumps(sidecar, indent=2).encode("utf-8"),
                  "application/json", upsert=True)
    return {**result, "status": "added", "weights_path": weights_path}


# ── Runs ──────────────────────────────────────────────────────────────────────

RUN_DIR = "uploads/imagehub-runs"
RUN_FORMAT = "imagehub-run/1"
MAX_RUN_IMAGES = 500
TOOL_NAME = r"[a-z0-9][a-z0-9._-]{0,49}"
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


def actor_role(cur, user_id):
    cur.execute("SELECT role::text FROM _fd.user_roles WHERE user_id = %s", (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def code_commit():
    """The git commit of this plugin's code, or None where git cannot tell (as in
    the image, which has no .git): results.json can then supply it."""
    try:
        out = subprocess.run(["git", "-C", PLUGIN_DIR, "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    commit = out.stdout.strip()
    return commit if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", commit) else None


def split_by_disk(images, disk_root):
    """``(on the disk, skipped)``: a run reads its images from the disk only."""
    on_disk, skipped = [], []
    for image in images:
        if os.path.exists(os.path.join(disk_root, image["source_zip"])):
            on_disk.append(image)
        else:
            reason = ("in the bucket only: the disk is not connected" if image["storage_path"]
                      else "not on the disk")
            skipped.append({"image_id": image["id"], "original_name": image["original_name"],
                            "reason": reason})
    return on_disk, skipped


def ground_truth(cur, image_ids, label):
    """``{image_id: regions}`` of one annotator's own annotations (not a run's), all
    of that annotator's files for an image together, in source file order."""
    cur.execute(
        "SELECT image_id, regions FROM _fd.imagehub_annotations "
        "WHERE image_id = ANY(%s::uuid[]) AND annotator_label = %s AND run_id IS NULL "
        "ORDER BY image_id, source_file",
        (list(image_ids), label),
    )
    regions = {}
    for image_id, rows in cur.fetchall():
        regions.setdefault(str(image_id), []).extend(rows or [])
    return regions


def running_duplicate(cur, owner_id, dataset, sha256, parameters, image_ids):
    """The id of a running run of this owner with the same model, parameters and
    images, or None. A done or failed run does not count: a rerun is allowed."""
    cur.execute(
        "SELECT id FROM _fd.imagehub_runs WHERE status = 'running' AND owner_id = %s "
        "AND dataset = %s AND weights_sha256 = %s AND parameters = %s::jsonb "
        "AND selection -> 'image_ids' = %s::jsonb ORDER BY started_at LIMIT 1",
        (owner_id, dataset, sha256, json.dumps(parameters), json.dumps(list(image_ids))),
    )
    row = cur.fetchone()
    return str(row[0]) if row else None


def image_entries(images, reader, regions=None):
    """Manifest entries, with each image's size read from the disk. Returns
    ``(entries, unreadable)``. With ``regions`` (ground truth asked for) every
    entry has ``ground_truth``: that annotator's regions, or None."""
    entries, unreadable = [], []
    for image in images:
        try:
            with Image.open(io.BytesIO(reader.from_disk(image))) as picture:
                width, height = picture.size
        except (OSError, KeyError, zipfile.BadZipFile, UnidentifiedImageError) as exc:
            reason = "cannot be read" if not isinstance(exc, FileNotFoundError) else str(exc)
            unreadable.append({"image_id": image["id"], "original_name": image["original_name"],
                               "reason": reason})
            continue
        entry = {
            "image_id": image["id"],
            "source_zip": image["source_zip"],
            "source_member": image["source_member"],
            "width": width,
            "height": height,
        }
        if regions is not None:
            entry["ground_truth"] = regions.get(image["id"])
        entries.append(entry)
    return entries, unreadable


def build_manifest(run_id, dataset, tool, parameters, weights, entries, ground_truth_label):
    """The run folder's ``manifest.json`` (format ``imagehub-run/1``). See the README."""
    return {
        "format": RUN_FORMAT,
        "run_id": run_id,
        "dataset": dataset,
        "tool": tool,
        "parameters": parameters,
        "weights": weights,
        "ground_truth_label": ground_truth_label,
        "nested_separator": ingest.NESTED_SEPARATOR,
        "images": entries,
    }


def _hand_over(path, like):
    """Give ``path`` the owner of ``like`` when running as root, as in the container,
    so the user on the host can write to it."""
    if getattr(os, "geteuid", lambda: None)() != 0:
        return
    stat = os.stat(like)
    os.chown(path, stat.st_uid, stat.st_gid)


def write_run_folder(run_dir, run_id, manifest, weights_bytes, weights_file):
    """Write ``<run_dir>/<run_id>/`` with the manifest and the weights; returns its path."""
    uploads = os.path.dirname(os.path.abspath(run_dir))
    if not os.path.isdir(run_dir):
        os.makedirs(run_dir)
        _hand_over(run_dir, uploads)
    folder = os.path.join(run_dir, run_id)
    os.mkdir(folder)
    try:
        _hand_over(folder, uploads)
        files = {
            "manifest.json": (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
            weights_file: weights_bytes,
        }
        for name, content in files.items():
            path = os.path.join(folder, name)
            with open(path, "wb") as fh:
                fh.write(content)
            _hand_over(path, uploads)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder


def start_run(cur, ds, filters, owner_id, sidecar, parameters, *, tool="cellpose",
              ground_truth_label=None, max_images=MAX_RUN_IMAGES, apply=False,
              run_dir=None):
    """Select the images, and with ``apply`` record the run and write its folder.
    Caller commits; on an error nothing is written. The owner's role decides the
    scope, as on the pages: an admin's filter sees every image, anyone else's only
    their own.

    Returns ``{"status", "run_id", "folder", "image_ids", "skipped", "manifest"}``;
    status is ``would start`` or ``started``.
    """
    run_dir = run_dir or RUN_DIR
    if not re.fullmatch(TOOL_NAME, tool or ""):
        raise RunError(f"tool {tool!r}: use lowercase letters, digits, '.', '_' or '-'")
    check_model_name(sidecar.get("name"))  # from the bucket; a file name in the run folder
    if not isinstance(parameters, dict):
        raise RunError("the parameters must be a JSON object")
    role = actor_role(cur, owner_id)
    scope = None if role == "admin" else owner_id
    images = select_export_images(cur, {**filters, "dataset": ds.id}, ds, scope)
    if not images:
        raise RunError("no images match this filter")
    if len(images) > max_images:
        raise RunError(f"{len(images)} images is over the limit of {max_images}. "
                       "Narrow the filter, or raise --max-images.")
    on_disk, skipped = split_by_disk(images, ingest.DISK_ROOT)
    if not on_disk:
        raise RunError(f"none of the {len(images)} images is on the disk: "
                       f"{skipped[0]['reason']}")
    regions = None
    if ground_truth_label:
        regions = ground_truth(cur, [i["id"] for i in on_disk], ground_truth_label)
        if not regions:
            raise RunError(f"no image in this selection has annotations by "
                           f"{ground_truth_label!r}")
    result = {"status": "would start", "run_id": None, "folder": None,
              "image_ids": [i["id"] for i in on_disk], "skipped": skipped, "manifest": None}
    sha256 = sidecar["sha256"]
    if not apply:
        result["duplicate_of"] = running_duplicate(cur, owner_id, ds.id, sha256, parameters,
                                                   result["image_ids"])
        return result

    reader = ImageReader(ingest.DISK_ROOT)
    try:
        entries, unreadable = image_entries(on_disk, reader, regions)
    finally:
        reader.close()
    skipped = skipped + unreadable
    if not entries:
        raise RunError("none of the selected images can be read from the disk")
    image_ids = [e["image_id"] for e in entries]
    duplicate = running_duplicate(cur, owner_id, ds.id, sha256, parameters, image_ids)
    if duplicate:
        raise RunError(f"run {duplicate} with this model, these parameters and these images "
                       "is still running. Import its results first, or close it.")
    weights_bytes = model_weights(sidecar)
    run_id = str(uuid.uuid4())
    selection = {"filter": filters, "image_ids": image_ids,
                 "ground_truth_label": ground_truth_label, "skipped": skipped}
    cur.execute(
        "INSERT INTO _fd.imagehub_runs (id, owner_id, dataset, tool, model_name, "
        "weights_sha256, weights_path, parameters, selection, n_images, code_commit) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)",
        (run_id, owner_id, ds.id, tool, sidecar["name"], sha256, sidecar["weights_path"],
         json.dumps(parameters), json.dumps(selection), len(entries), code_commit()),
    )
    weights = {"sha256": sha256, "file": sidecar["name"], "name": sidecar["name"]}
    manifest = build_manifest(run_id, ds.id, tool, parameters, weights, entries,
                              ground_truth_label)
    folder = write_run_folder(run_dir, run_id, manifest, weights_bytes, sidecar["name"])
    return {**result, "status": "started", "run_id": run_id, "folder": folder,
            "image_ids": image_ids, "skipped": skipped, "manifest": manifest}


def remove_run_folder(run_id, run_dir=None):
    """Delete a run's folder, if it is there. Returns whether it was."""
    folder = os.path.join(run_dir or RUN_DIR, str(uuid.UUID(str(run_id))))
    if not os.path.isdir(folder):
        return False
    shutil.rmtree(folder)
    return True

# ── Results ───────────────────────────────────────────────────────────────────

RESULTS_FORMAT = "imagehub-results/1"
RESULTS_FILE = "results.json"
CLOSING = ("done", "failed")
IMAGE_METRICS = {"precision": float, "recall": float, "f1": float, "n_true": int, "n_pred": int}
SUMMARY_METRICS = {**IMAGE_METRICS, "n_images": int}
MAX_PROBLEMS = 20  # listed in the error; more are counted


def run_label(run_id):
    """The annotator label of a run's annotations."""
    return f"run-{str(run_id)[:8]}"


def load_run(cur, run_id):
    cur.execute(
        "SELECT id, owner_id, dataset, tool, status, selection, code_commit, finished_at "
        "FROM _fd.imagehub_runs WHERE id = %s", (run_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    columns = ("id", "owner_id", "dataset", "tool", "status", "selection", "code_commit",
               "finished_at")
    run = dict(zip(columns, row))
    run["id"], run["owner_id"] = str(run["id"]), str(run["owner_id"])
    return run


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value \
        and value not in (float("inf"), float("-inf"))


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_metrics(metrics, spec, where, problems):
    if not isinstance(metrics, dict):
        problems.append(f"{where}: must be an object")
        return
    unknown = sorted(set(metrics) - set(spec) - {"iou_threshold"})
    if unknown:
        problems.append(f"{where}: unknown keys {unknown}")
    for key, kind in spec.items():
        value = metrics.get(key)
        if kind is int and not _whole(value):
            problems.append(f"{where}.{key}: must be a whole number >= 0")
        elif kind is float and not (_number(value) and 0 <= value <= 1):
            problems.append(f"{where}.{key}: must be a number from 0 to 1")
    if "iou_threshold" in metrics and metrics["iou_threshold"] != 0.5:
        problems.append(f"{where}.iou_threshold: must be 0.5")


def _check_polygon(region, where, problems):
    shape = region.get("shape_attributes") if isinstance(region, dict) else None
    if not isinstance(shape, dict) or shape.get("name") != "polygon":
        problems.append(f"{where}: must be a VIA polygon region")
        return
    xs, ys = shape.get("all_points_x"), shape.get("all_points_y")
    if not (isinstance(xs, list) and isinstance(ys, list) and len(xs) == len(ys) >= 3
            and all(_number(v) and v >= 0 for v in xs + ys)):
        problems.append(f"{where}: needs all_points_x and all_points_y, equally long, "
                        "at least 3 points, numbers >= 0")
    if not isinstance(region.get("region_attributes", {}), dict):
        problems.append(f"{where}.region_attributes: must be an object")


def validate_results(results, run):
    """Check a results.json against its run. Returns ``(images, missing)``: the
    image entries in file order, and the run's image ids it has no entry for.
    Raises RunError listing what is wrong."""
    problems = []
    if not isinstance(results, dict) or results.get("format") != RESULTS_FORMAT:
        raise RunError(f"{RESULTS_FILE}: format must be {RESULTS_FORMAT!r}")
    if results.get("run_id") != run["id"]:
        problems.append(f"run_id: {results.get('run_id')!r} is not this run ({run['id']})")
    status = results.get("status", "done")
    if status not in CLOSING:
        problems.append(f"status: must be one of {list(CLOSING)}")
    if status == "done" and not isinstance(results.get("tool_version"), str):
        problems.append("tool_version: a done run needs the tool's version as text")
    for key in ("environment", "timings"):
        if not isinstance(results.get(key, {}), dict):
            problems.append(f"{key}: must be an object")
    commit = results.get("code_commit")
    if commit is not None and not (isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{7,40}", commit)):
        problems.append("code_commit: must be a git commit (hex)")
    if "error" in results and not isinstance(results["error"], str):
        problems.append("error: must be text")
    with_truth = bool((run["selection"] or {}).get("ground_truth_label"))
    if "summary" in results:
        if not with_truth:
            problems.append("summary: this run has no ground truth to score against")
        else:
            _check_metrics(results["summary"], SUMMARY_METRICS, "summary", problems)

    allowed = (run["selection"] or {}).get("image_ids") or []
    images = results.get("images", [])
    if not isinstance(images, list):
        problems.append("images: must be a list")
        images = []
    if status == "done" and not images:
        problems.append("images: a done run needs at least one image")
    seen = set()
    for n, image in enumerate(images):
        where = f"images[{n}]"
        if not isinstance(image, dict):
            problems.append(f"{where}: must be an object")
            continue
        image_id = image.get("image_id")
        if image_id not in allowed:
            problems.append(f"{where}.image_id: {image_id!r} is not an image of this run")
        elif image_id in seen:
            problems.append(f"{where}.image_id: {image_id} appears twice")
        seen.add(image_id)
        regions = image.get("regions")
        if not isinstance(regions, list):
            problems.append(f"{where}.regions: must be a list")
            regions = []
        for k, region in enumerate(regions):
            _check_polygon(region, f"{where}.regions[{k}]", problems)
        if image.get("n_objects") != len(regions):
            problems.append(f"{where}.n_objects: must equal the number of regions ({len(regions)})")
        mask = image.get("mask_sha256")
        if mask is not None and not (isinstance(mask, str) and re.fullmatch(SHA256, mask)):
            problems.append(f"{where}.mask_sha256: must be a sha256 or null")
        if "metrics" in image:
            if not with_truth:
                problems.append(f"{where}.metrics: this run has no ground truth to score against")
            else:
                _check_metrics(image["metrics"], IMAGE_METRICS, f"{where}.metrics", problems)
                if isinstance(image["metrics"], dict) and \
                        image["metrics"].get("n_pred") != len(regions):
                    problems.append(f"{where}.metrics.n_pred: must equal the number of regions")
    if problems:
        shown = problems[:MAX_PROBLEMS]
        more = len(problems) - len(shown)
        raise RunError(f"{RESULTS_FILE} has {len(problems)} problem(s):\n  "
                       + "\n  ".join(shown) + (f"\n  ... and {more} more" if more else ""))
    return images, [i for i in allowed if i not in seen]


def read_results(folder):
    path = os.path.join(folder, RESULTS_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise RunError(f"no {RESULTS_FILE} in {folder}") from None
    except ValueError as exc:
        raise RunError(f"{path} is not JSON: {exc}") from None


def import_results(cur, folder, actor, *, apply=False):
    """Check ``<folder>/results.json`` and, with ``apply``, write its regions as
    annotations of the run and close the run. Caller commits.

    ``actor`` must own the run, or be an admin. The annotations belong to the run's
    owner, so they go with the run. A closed run is left as it is: importing again
    changes nothing.

    Returns ``{"status", "run", "rows", "missing", "metrics"}``; status is
    ``closed already``, ``would import`` or ``imported``; ``rows`` is
    ``[(image_id, n_objects, status)]``.
    """
    results = read_results(folder)
    run_id = results.get("run_id") if isinstance(results, dict) else None
    if not isinstance(run_id, str) or os.path.basename(os.path.normpath(folder)) != run_id:
        raise RunError(f"{RESULTS_FILE}: run_id must be the run folder's name")
    try:
        run = load_run(cur, str(uuid.UUID(run_id)))
    except ValueError:
        run = None
    if run is None:
        raise RunError(f"no run {run_id}")
    if actor_role(cur, actor) != "admin" and run["owner_id"] != actor:
        raise RunError(f"run {run_id} belongs to someone else")
    if run["status"] != "running":
        return {"status": "closed already", "run": run, "rows": [], "missing": [], "metrics": {}}
    images, missing = validate_results(results, run)
    cur.execute("SELECT id FROM _fd.imagehub_images WHERE id = ANY(%s::uuid[])",
                ([i["image_id"] for i in images],))
    present = {str(row[0]) for row in cur.fetchall()}
    gone = [i["image_id"] for i in images if i["image_id"] not in present]
    if gone:
        raise RunError(f"{len(gone)} image(s) of this run were deleted since it started: "
                       + ", ".join(gone[:5]))

    status = results.get("status", "done")
    metrics = {
        "n_objects": sum(i["n_objects"] for i in images),
        "missing_image_ids": missing,
        "timings": results.get("timings", {}),
        "images": {i["image_id"]: {"n_objects": i["n_objects"], "mask_sha256": i.get("mask_sha256"),
                                   **({"metrics": i["metrics"]} if "metrics" in i else {})}
                   for i in images},
    }
    if "summary" in results:
        metrics["summary"] = results["summary"]
    if "error" in results:
        metrics["error"] = results["error"]
    result = {"status": "would import", "run": run, "missing": missing, "metrics": metrics,
              "run_status": status,
              "rows": [(i["image_id"], i["n_objects"], "would write") for i in images]}
    if not apply:
        return result

    label, source_file = run_label(run["id"]), f"run:{run['id']}"
    rows = []
    for image in images:
        cur.execute(
            "INSERT INTO _fd.imagehub_annotations "
            "(owner_id, image_id, annotator_label, source, regions, source_file, run_id) "
            "VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s) "
            "ON CONFLICT (image_id, annotator_label, source_file) DO UPDATE "
            "SET regions = EXCLUDED.regions, updated_at = now() "
            "WHERE _fd.imagehub_annotations.regions IS DISTINCT FROM EXCLUDED.regions "
            "RETURNING (xmax = 0)",
            (run["owner_id"], image["image_id"], label, run["tool"],
             json.dumps(image["regions"]), source_file, run["id"]),
        )
        returned = cur.fetchone()
        rows.append((image["image_id"], image["n_objects"],
                     "unchanged" if returned is None else "inserted" if returned[0] else "updated"))
    cur.execute(
        "UPDATE _fd.imagehub_runs SET status = %s, tool_version = %s, environment = %s::jsonb, "
        "code_commit = COALESCE(code_commit, %s), metrics = %s::jsonb, finished_at = now(), "
        "updated_at = now() WHERE id = %s AND status = 'running'",
        (status, results.get("tool_version"), json.dumps(results.get("environment", {})),
         results.get("code_commit"), json.dumps(metrics), run["id"]),
    )
    if cur.rowcount != 1:
        raise RunError(f"run {run['id']} was closed while importing; nothing written")
    return {**result, "status": "imported", "rows": rows}

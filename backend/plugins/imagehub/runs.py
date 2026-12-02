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
SHA256 = re.compile(r"^[0-9a-f]{64}$")
# Becomes part of a bucket key and a file name in the run folder.
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class RunError(Exception):
    """A request that cannot be done; the message is for the user."""


def sha256_bytes(content):
    return hashlib.sha256(content).hexdigest()


def model_keys(sha256, name):
    """``(weights key, sidecar key)`` in the models bucket."""
    return f"models/{sha256}_{name}", f"models/{sha256}.json"


def check_model_name(name):
    if not MODEL_NAME.match(name or ""):
        raise RunError(
            f"model name {name!r}: use letters, digits, '.', '_' or '-' (at most 100), "
            "starting with a letter or digit"
        )


def check_sha256(sha256):
    if not SHA256.match(sha256 or ""):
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
TOOL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,49}$")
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
    if not TOOL_NAME.match(tool or ""):
        raise RunError(f"tool {tool!r}: use lowercase letters, digits, '.', '_' or '-'")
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

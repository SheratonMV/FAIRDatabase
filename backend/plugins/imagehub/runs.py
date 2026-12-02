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
"""
import datetime
import hashlib
import json
import re

import requests

from kernel.storage import signed_url, upload_stream

from .export import bucket_bytes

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

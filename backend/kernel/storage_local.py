"""Plugin file storage in a folder on disk (portable mode stand-in for Supabase Storage).

``kernel.storage`` calls these functions instead of the Supabase client when
``FAIRDB_MODE=portable``. Files live at ``<FAIRDB_STORAGE_DIR>/<bucket>/<key>``.

What keeps it safe:

* **No escaping the bucket folder.** Object keys come partly from user input
  (file names), so a key like ``../../secret`` or ``C:\\x`` is refused, and the
  final path is checked to still sit inside the bucket folder after the
  operating system has resolved it (``resolve``).
* **Size limit per bucket**, from the plugin manifest (``size_limit``), as
  Supabase enforced it on its side.
* **No half-written files**: data goes to a temporary file in the same folder
  and is moved into place in one step (``os.replace``).
* **Temporary download links** carry a token signed with the app's
  ``SECRET_KEY`` that names one object and expires (``itsdangerous``). Changing
  any character of the token makes it invalid. Served by ``src/files/routes.py``.
"""
import os
import re
import tempfile
from pathlib import Path

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_SALT = "fairdb-local-storage-v1"
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_CHUNK = 1024 * 1024
# Names Windows treats as devices, not files ("NUL.txt" writes nowhere).
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}


class StorageError(Exception):
    pass


def root() -> Path:
    path = os.getenv("FAIRDB_STORAGE_DIR")
    if not path:
        raise StorageError("FAIRDB_STORAGE_DIR is not set (portable mode).")
    return Path(path)


def _bucket_dir(bucket: str) -> Path:
    if not _BUCKET_RE.match(bucket or ""):
        raise StorageError(f"invalid bucket name {bucket!r}")
    return root() / bucket


def _check_key(key: str) -> list:
    """Split an object key into safe path parts or raise.

    Allowed: ``a/b/c.png``. Refused: empty, leading ``/``, ``..`` or ``.``
    parts, backslashes, drive letters, control characters.
    """
    if not key or len(key) > 1024:
        raise StorageError("invalid object key")
    if "\\" in key or "\x00" in key or any(ord(ch) < 32 for ch in key):
        raise StorageError("invalid object key")
    parts = key.split("/")
    for part in parts:
        if part in ("", ".", "..") or ":" in part or part != part.strip():
            raise StorageError("invalid object key")
        # Windows drops a trailing dot and maps device names, so two keys
        # could end up as one file; refuse them on every system alike.
        if part.endswith(".") or part.split(".")[0].upper() in _WINDOWS_RESERVED:
            raise StorageError("invalid object key")
    return parts


def _object_path(bucket: str, key: str) -> Path:
    base = _bucket_dir(bucket).resolve()
    path = base.joinpath(*_check_key(key)).resolve()
    if base != path and base not in path.parents:
        raise StorageError("object key escapes its bucket")
    return path


def create_bucket(bucket: str) -> None:
    d = _bucket_dir(bucket)
    d.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(d, 0o700)


def upload(bucket, key, fileobj, *, upsert=False, size_limit=None):
    path = _object_path(bucket, key)
    if path.exists() and not upsert:
        raise StorageError("object already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(fileobj, (bytes, bytearray)):
        import io
        fileobj = io.BytesIO(fileobj)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".upload-")
    written = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = fileobj.read(_CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if size_limit is not None and written > size_limit:
                    raise StorageError(
                        f"object larger than the bucket limit ({size_limit} bytes)"
                    )
                out.write(chunk)
        if not upsert and path.exists():
            raise StorageError("object already exists")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def exists(bucket, key) -> bool:
    try:
        return _object_path(bucket, key).is_file()
    except StorageError:
        return False


def download(bucket, key) -> bytes:
    path = _object_path(bucket, key)
    if not path.is_file():
        raise StorageError("no such object")
    return path.read_bytes()


def remove(bucket, key) -> None:
    path = _object_path(bucket, key)
    if path.is_file():
        path.unlink()


# ── temporary download links ──────────────────────────────────────────────────

def _serializer():
    from flask import current_app
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=_SALT)


def make_token(bucket, key, ttl) -> str:
    _object_path(bucket, key)  # refuse to sign an unsafe key
    return _serializer().dumps({"b": bucket, "k": key, "t": int(ttl)})


def read_token(token):
    """Return ``(bucket, key)`` for a valid, unexpired token, else ``None``."""
    s = _serializer()
    try:
        data = s.loads(token)  # signature check only; expiry comes next
        bucket, key, ttl = data["b"], data["k"], int(data["t"])
        s.loads(token, max_age=ttl)
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None
    return bucket, key


def signed_url(bucket, key, ttl):
    """Absolute link to the object, or ``None`` when it does not exist.

    The host comes from ``FAIRDB_PUBLIC_URL`` (set by the launcher), never from
    the request's Host header, so a crafted request cannot make the app hand
    out links pointing elsewhere.
    """
    if not exists(bucket, key):
        return None
    base = os.getenv("FAIRDB_PUBLIC_URL", "http://127.0.0.1:5000").rstrip("/")
    return f"{base}/_files/{make_token(bucket, key, ttl)}"

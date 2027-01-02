"""Portable file storage: a folder per bucket, safe keys, size/type limits, signed links."""
import io
import time

import pytest
from flask import Flask

from kernel import storage, storage_local
from src.files.routes import routes as files_routes

BUCKET = "pbpk-artifacts"


@pytest.fixture
def app(portable_env):
    app = Flask("portable-storage-test")
    app.config["SECRET_KEY"] = "test-secret-key-that-is-long-enough"
    app.register_blueprint(files_routes)
    storage.register_bucket("pbpk", {"id": BUCKET, "size_limit": 100,
                                     "mime_whitelist": {"image/png", "text/html"}})
    with app.app_context():
        storage_local.create_bucket(BUCKET)
        yield app


def _put(key, data=b"\x89PNG", mime="image/png", **kw):
    return storage.upload_stream(BUCKET, key, io.BytesIO(data), mime, **kw)


def test_round_trip(app):
    assert _put("run_1/a.png") == f"{BUCKET}/run_1/a.png"
    assert storage.download_object(f"{BUCKET}/run_1/a.png") == b"\x89PNG"
    assert storage.delete_object(f"{BUCKET}/run_1/a.png")
    assert storage.download_object(f"{BUCKET}/run_1/a.png") is None


def test_no_silent_overwrite(app):
    _put("run_1/a.png")
    with pytest.raises(storage_local.StorageError):
        _put("run_1/a.png", b"other")
    _put("run_1/a.png", b"other", upsert=True)
    assert storage.download_object(f"{BUCKET}/run_1/a.png") == b"other"


def test_size_limit_and_no_leftovers(app, portable_env):
    with pytest.raises(storage_local.StorageError):
        _put("run_1/big.png", b"x" * 101)
    folder = portable_env / "storage" / BUCKET / "run_1"
    assert list(folder.iterdir()) == []


def test_type_whitelist(app):
    with pytest.raises(PermissionError):
        _put("run_1/x.exe", mime="application/x-msdownload")


@pytest.mark.parametrize("key", [
    "../escape.png", "/abs.png", "a/../../b.png", "C:/x.png", "a\\b.png",
    "NUL.png", "con", "a/./b", "dot./x", "a//b", " lead.png", "x\x00.png", "",
])
def test_unsafe_keys_refused(app, key):
    with pytest.raises(storage_local.StorageError):
        storage_local._object_path(BUCKET, key)


def test_other_plugins_bucket_refused(app):
    from kernel.context import set_current_plugin
    with app.test_request_context("/imagehub/x"):
        set_current_plugin("imagehub")
        with pytest.raises(PermissionError):
            storage.download_object(f"{BUCKET}/run_1/a.png")
        with pytest.raises(PermissionError):
            _put("run_1/a.png")


def test_signed_link_serves_and_expires(app):
    _put("run_1/a.png")
    url = storage.signed_url(f"{BUCKET}/run_1/a.png", ttl=1)
    assert url.startswith("http://127.0.0.1:5999/_files/")
    path = url[len("http://127.0.0.1:5999"):]
    client = app.test_client()
    resp = client.get(path)
    assert resp.status_code == 200 and resp.data == b"\x89PNG"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get(path[:-2] + ("xy" if not path.endswith("xy") else "zz")).status_code == 404
    time.sleep(2.1)
    assert client.get(path).status_code == 404


def test_no_link_for_missing_object(app):
    assert storage.signed_url(f"{BUCKET}/run_1/missing.png") is None


def test_html_is_downloaded_not_rendered(app):
    _put("run_1/page.html", b"<script>alert(1)</script>", mime="text/html")
    url = storage.signed_url(f"{BUCKET}/run_1/page.html")
    resp = app.test_client().get(url[len("http://127.0.0.1:5999"):])
    assert resp.mimetype == "application/octet-stream"
    assert resp.headers["Content-Disposition"].startswith("attachment")
    assert "sandbox" in resp.headers["Content-Security-Policy"]


def test_link_signed_with_other_key_refused(app):
    _put("run_1/a.png")
    with app.app_context():
        app.config["SECRET_KEY"] = "a-different-secret-key-entirely"
        forged = storage_local.make_token(BUCKET, "run_1/a.png", 600)
        app.config["SECRET_KEY"] = "test-secret-key-that-is-long-enough"
    assert app.test_client().get(f"/_files/{forged}").status_code == 404

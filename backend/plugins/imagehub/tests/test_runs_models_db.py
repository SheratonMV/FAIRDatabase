"""flask imagehub add-model against the throwaway stack's bucket. The weights are
random bytes, a new set per test, so tests never see each other's models."""
import hashlib
import json
import os

import pytest

from app import get_db
from config import supabase_extension
from kernel.storage import delete_object
from plugins.imagehub import runs

from .test_ownership import _new_user


@pytest.fixture
def models(app, tmp_path):
    curator_id, _ = _new_user(app, "curator")
    accessor_id, _ = _new_user(app, "accessor")
    emails = {}
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT id, email FROM auth.users WHERE id = ANY(%s::uuid[])",
                        ([curator_id, accessor_id],))
            emails = {str(i): e for i, e in cur.fetchall()}
        db.rollback()
    content = os.urandom(4096)
    path = tmp_path / "weights.bin"
    path.write_bytes(content)
    sha = hashlib.sha256(content).hexdigest()

    def cli(*args):
        return app.test_cli_runner().invoke(args=["imagehub", "add-model", *args])

    yield {"cli": cli, "path": str(path), "content": content, "sha": sha, "app": app,
           "tmp": tmp_path, "curator": emails[curator_id], "accessor": emails[accessor_id],
           "curator_id": curator_id}

    with app.app_context():
        for key in (f"models/{sha}_organoid", f"models/{sha}_other", f"models/{sha}.json"):
            delete_object(f"{runs.MODELS_BUCKET}/{key}")
        db = get_db()
        with db.cursor() as cur:
            ids = [curator_id, accessor_id]
            cur.execute("DELETE FROM _fd.plugin_audit WHERE actor = ANY(%s::uuid[])", (ids,))
            cur.execute("DELETE FROM _fd.user_roles WHERE user_id = ANY(%s::uuid[])", (ids,))
        db.commit()
        for user_id in ids:
            supabase_extension.client.auth.admin.delete_user(user_id)


def _find(models):
    with models["app"].app_context():
        return runs.find_model(models["sha"])


def test_dry_run_prints_the_sha256_and_uploads_nothing(models):
    result = models["cli"]("--file", models["path"], "--name", "organoid")
    assert result.exit_code == 0, result.output
    assert f"sha256: {models['sha']}" in result.output
    assert "would add" in result.output and "DRY RUN" in result.output
    assert _find(models) is None


def test_apply_uploads_the_weights_and_their_sidecar(models):
    result = models["cli"](
        "--file", models["path"], "--name", "organoid", "--as", models["curator"],
        "--source-url", "https://example.org/weights", "--licence", "CC-BY-4.0", "--apply",
    )
    assert result.exit_code == 0, result.output
    assert "added | organoid | 4096 bytes" in result.output.splitlines()
    sidecar = _find(models)
    assert sidecar["format"] == "imagehub-model/1" and sidecar["sha256"] == models["sha"]
    assert sidecar["name"] == "organoid" and sidecar["size_bytes"] == 4096
    assert sidecar["weights_path"] == f"imagehub-models/models/{models['sha']}_organoid"
    assert sidecar["source_url"] == "https://example.org/weights"
    assert sidecar["licence"] == "CC-BY-4.0" and sidecar["added_by"] == models["curator_id"]
    with models["app"].app_context():
        assert runs.model_weights(sidecar) == models["content"]
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT after_state FROM _fd.plugin_audit WHERE actor = %s "
                        "AND resource = 'imagehub_models' AND action = 'add'",
                        (models["curator_id"],))
            (after,) = cur.fetchone()
        db.rollback()
    after = after if isinstance(after, dict) else json.loads(after)
    assert after["sha256"] == models["sha"]


def test_the_same_weights_are_not_added_twice_under_any_name(models):
    args = ("--file", models["path"], "--as", models["curator"], "--apply")
    assert models["cli"](*args, "--name", "organoid").exit_code == 0
    first = _find(models)
    again = models["cli"](*args, "--name", "other")
    assert again.exit_code == 0, again.output
    assert "exists | organoid | 4096 bytes" in again.output.splitlines()  # first name stays
    assert f"sha256: {models['sha']}" in again.output
    assert _find(models) == first                               # sidecar unchanged
    with models["app"].app_context():
        assert runs.signed_url(f"imagehub-models/models/{models['sha']}_other", 60) is None


def test_apply_needs_an_admin_or_curator(models):
    no_as = models["cli"]("--file", models["path"], "--name", "organoid", "--apply")
    assert no_as.exit_code != 0 and "--apply needs --as" in no_as.output
    accessor = models["cli"]("--file", models["path"], "--name", "organoid",
                             "--as", models["accessor"], "--apply")
    assert accessor.exit_code != 0 and "needs admin or curator" in str(accessor.exception)
    assert _find(models) is None


@pytest.mark.parametrize("name", ["", "../up", "a b", "-x", "x" * 101, "naïve", "organoid\n"])
def test_a_name_that_cannot_be_a_key_is_refused(models, name):
    result = models["cli"]("--file", models["path"], "--name", name)
    assert result.exit_code != 0 and "model name" in result.output


def test_weights_over_the_bucket_limit_are_refused(models, monkeypatch):
    monkeypatch.setattr(runs, "MAX_WEIGHTS_BYTES", 1024)
    result = models["cli"]("--file", models["path"], "--name", "organoid")
    assert result.exit_code != 0 and "over the bucket's limit" in result.output


def test_an_empty_file_is_refused(models):
    empty = models["tmp"] / "empty.bin"
    empty.write_bytes(b"")
    result = models["cli"]("--file", str(empty), "--name", "organoid")
    assert result.exit_code != 0 and "empty" in result.output


def test_model_keys_and_sha_checks():
    sha = "0" * 64
    assert runs.model_keys(sha, "m") == (f"models/{sha}_m", f"models/{sha}.json")
    for bad in ("", "0" * 63, "G" * 64, "A" * 64, sha + "\n"):
        with pytest.raises(runs.RunError):
            runs.check_sha256(bad)
    runs.check_sha256(sha)

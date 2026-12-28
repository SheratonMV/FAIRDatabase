import base64
import hashlib
import os
import uuid
from unittest.mock import MagicMock, patch

import pytest

from app import get_db
from config import supabase_extension
from plugins.sensitive.plugin import PLUGIN


STORAGE_TARGET = "kernel.storage.supabase_extension.client.storage"
PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _new_user(app, role, label):
    with app.app_context():
        user = supabase_extension.client.auth.admin.create_user({
            "email": f"sensitive-{label}-{uuid.uuid4().hex[:10]}@test.com",
            "password": uuid.uuid4().hex,
            "email_confirm": True,
        }).user
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role",
                (str(user.id), role),
            )
        db.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = str(user.id)
        session["email"] = user.email
    return str(user.id), user.email, client


def _apply_schema(app):
    with app.app_context():
        db = get_db()
        with open(os.path.join(PLUGIN_DIR, "sql/001_schema.sql"), encoding="utf-8") as handle:
            migration = handle.read()
        with db.cursor() as cur:
            cur.execute(migration)
            cur.execute(migration)
        db.commit()


def _storage():
    bucket = MagicMock()
    bucket.upload.return_value = {"Key": "ok"}
    bucket.remove.return_value = {"data": []}
    bucket.create_signed_url.return_value = {"signedURL": "https://storage.example/signed"}
    storage = MagicMock()
    storage.from_.return_value = bucket
    return storage, bucket


def _b64(value):
    return base64.b64encode(value).decode("ascii")


@pytest.fixture
def sensitive_stack(app):
    _apply_schema(app)
    owner_id, owner_email, owner = _new_user(app, "curator", "owner")
    recipient_id, recipient_email, recipient = _new_user(app, "accessor", "recipient")
    other_id, _, other = _new_user(app, "accessor", "other")
    admin_id, _, admin = _new_user(app, "admin", "admin")
    table = f"sensitive_test_{uuid.uuid4().hex[:12]}"
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO _fd.metadata_tables (table_name, main_table, owner_id) "
                "VALUES (%s, %s, %s) RETURNING id",
                (table, table, owner_id),
            )
            dataset_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO _fd.dataset_grants (dataset_id, user_id, granted_by) "
                "VALUES (%s, %s, %s)",
                (dataset_id, recipient_id, owner_id),
            )
        db.commit()
    storage, bucket = _storage()
    ids = (owner_id, recipient_id, other_id, admin_id)
    with patch(STORAGE_TARGET, new=storage):
        yield {
            "app": app, "owner": owner, "recipient": recipient, "other": other,
            "admin": admin, "owner_id": owner_id, "recipient_id": recipient_id,
            "other_id": other_id, "admin_id": admin_id, "table": table,
            "dataset_id": dataset_id, "bucket": bucket,
        }
    with app.app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "DELETE FROM _fd.sensitive_blob_removals WHERE owner_id = ANY(%s::uuid[])",
                (list(ids),),
            )
            cur.execute(
                "DELETE FROM _fd.sensitive_key_wraps WHERE recipient_id = ANY(%s::uuid[]) "
                "OR owner_id = ANY(%s::uuid[])",
                (list(ids), list(ids)),
            )
            cur.execute("DELETE FROM _fd.sensitive_datasets WHERE dataset_id = %s", (dataset_id,))
            cur.execute("DELETE FROM _fd.sensitive_user_keys WHERE user_id = ANY(%s::uuid[])", (list(ids),))
            cur.execute("DELETE FROM _fd.metadata_tables WHERE id = %s", (dataset_id,))
            cur.execute("DELETE FROM _fd.plugin_audit WHERE actor = ANY(%s::uuid[])", (list(ids),))
            cur.execute("DELETE FROM _fd.user_roles WHERE user_id = ANY(%s::uuid[])", (list(ids),))
        db.commit()
    for user_id in ids:
        supabase_extension.client.auth.admin.delete_user(user_id)


def _fingerprint(value):
    return "fairseal-v1:" + hashlib.sha256(value).hexdigest()


def _register(client, public_key, fingerprint):
    return client.put("/sensitive/keys/me", json={
        "public_key": _b64(public_key), "fingerprint": fingerprint, "algo": "x25519",
    })


def _upload(stack, ciphertext=b"ciphertext-v1", owner_wrap=b"owner-wrap-v1"):
    return stack["owner"].post(f"/sensitive/datasets/{stack['table']}", json={
        "column_names": ["diagnosis"],
        "ciphertext": _b64(ciphertext),
        "wrapped_key": _b64(owner_wrap),
        "key_version": 1,
        "valid_until": "2027-01-31",
    })


def _grant(stack, wrapped_key=b"recipient-wrap-v1"):
    return stack["owner"].post(f"/sensitive/datasets/{stack['table']}/wraps", json={
        "recipient_id": stack["recipient_id"],
        "wrapped_key": _b64(wrapped_key),
        "key_version": 1,
        "valid_until": "2027-01-31",
    })


def test_key_upload_read_and_revoke_flow(sensitive_stack):
    stack = sensitive_stack
    assert _register(stack["owner"], b"owner-public", _fingerprint(b"owner-public")).status_code == 200
    assert _register(stack["recipient"], b"recipient-public", _fingerprint(b"recipient-public")).status_code == 200
    response = _upload(stack)
    assert response.status_code == 201, response.get_data(as_text=True)
    assert response.get_json()["key_version"] == 1
    assert stack["owner"].get(f"/sensitive/datasets/{stack['table']}").status_code == 200
    assert stack["recipient"].get(f"/sensitive/datasets/{stack['table']}").status_code == 403
    assert stack["admin"].get(f"/sensitive/datasets/{stack['table']}").status_code == 403
    assert _grant(stack).status_code == 201
    assert stack["recipient"].get(f"/sensitive/datasets/{stack['table']}").status_code == 200
    wrap = stack["recipient"].get(f"/sensitive/datasets/{stack['table']}/wraps/me")
    assert wrap.status_code == 200
    assert wrap.get_json()["wrapped_key"] == _b64(b"recipient-wrap-v1")
    assert wrap.get_json()["owner_id"] == str(stack["owner_id"])
    assert stack["other"].get(f"/sensitive/datasets/{stack['table']}").status_code == 403
    assert stack["admin"].post(f"/sensitive/datasets/{stack['table']}/wraps", json={
        "recipient_id": stack["other_id"], "wrapped_key": _b64(b"other-wrap"),
    }).status_code == 403
    revoked = stack["admin"].delete(
        f"/sensitive/datasets/{stack['table']}/wraps/{stack['recipient_id']}", json={}
    )
    assert revoked.status_code == 200
    assert stack["recipient"].get(f"/sensitive/datasets/{stack['table']}").status_code == 403
    with stack["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM _fd.dataset_grants WHERE dataset_id = %s AND user_id = %s",
                (stack["dataset_id"], stack["recipient_id"]),
            )
            assert cur.fetchone() is not None


def test_key_reset_invalidates_wraps_and_is_audited(sensitive_stack):
    stack = sensitive_stack
    _register(stack["owner"], b"owner-public", _fingerprint(b"owner-public"))
    _register(stack["recipient"], b"recipient-public", _fingerprint(b"recipient-public"))
    assert _upload(stack).status_code == 201
    assert _grant(stack).status_code == 201
    response = _register(stack["recipient"], b"new-recipient-public", _fingerprint(b"new-recipient-public"))
    assert response.status_code == 200
    assert response.get_json()["key_changed"] is True
    assert response.get_json()["removed_wraps"] == 1
    assert stack["recipient"].get(f"/sensitive/datasets/{stack['table']}").status_code == 403
    with stack["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT action, after_state FROM _fd.plugin_audit "
                "WHERE resource = 'sensitive_user_keys' AND actor = %s ORDER BY created_at DESC LIMIT 1",
                (stack["recipient_id"],),
            )
            action, after = cur.fetchone()
            assert action == "update"
            assert after["key_changed"] is True
            assert after["affected_datasets"] == [stack["dataset_id"]]
    page = stack["owner"].get("/sensitive/ui")
    assert page.status_code == 200
    assert b"Key changed; give access again." in page.data


def test_rotate_replaces_blob_and_wraps_then_admin_erases(sensitive_stack):
    stack = sensitive_stack
    _register(stack["owner"], b"owner-public", _fingerprint(b"owner-public"))
    _register(stack["recipient"], b"recipient-public", _fingerprint(b"recipient-public"))
    assert _upload(stack).status_code == 201
    assert _grant(stack).status_code == 201
    response = stack["owner"].post(f"/sensitive/datasets/{stack['table']}/rotate", json={
        "valid_until": "2027-02-28",
        "previous_key_version": 1,
        "key_version": 2,
        "ciphertext": _b64(b"ciphertext-v2"),
        "wraps": [
            {"recipient_id": stack["owner_id"], "wrapped_key": _b64(b"owner-wrap-v2")},
            {"recipient_id": stack["recipient_id"], "wrapped_key": _b64(b"recipient-wrap-v2")},
        ],
    })
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["key_version"] == 2
    assert response.get_json()["old_blob_removed"] is True
    assert response.get_json()["pending_cleanup"] is False
    assert stack["recipient"].get(f"/sensitive/datasets/{stack['table']}/wraps/me").get_json()["wrapped_key"] == _b64(b"recipient-wrap-v2")
    deleted = stack["admin"].delete(f"/sensitive/datasets/{stack['table']}", json={})
    assert deleted.status_code == 200
    assert deleted.get_json()["blob_deleted"] is True
    assert deleted.get_json()["pending_cleanup"] is False
    with stack["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM _fd.sensitive_datasets WHERE dataset_id = %s", (stack["dataset_id"],))
            assert cur.fetchone() is None
            cur.execute("SELECT 1 FROM _fd.sensitive_key_wraps WHERE dataset_id = %s", (stack["dataset_id"],))
            assert cur.fetchone() is None


def test_failed_blob_erasure_leaves_durable_cleanup(sensitive_stack):
    stack = sensitive_stack
    _register(stack["owner"], b"owner-public", _fingerprint(b"owner-public"))
    assert _upload(stack).status_code == 201
    stack["bucket"].remove.side_effect = PermissionError("storage denied")
    response = stack["owner"].delete(f"/sensitive/datasets/{stack['table']}", json={})
    assert response.status_code == 503
    assert response.get_json()["pending_cleanup"] is True
    with stack["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM _fd.sensitive_datasets WHERE dataset_id = %s",
                (stack["dataset_id"],),
            )
            assert cur.fetchone() is None
            cur.execute(
                "SELECT 1 FROM _fd.sensitive_blob_removals WHERE dataset_id = %s",
                (stack["dataset_id"],),
            )
            assert cur.fetchone() is not None
    stack["bucket"].remove.side_effect = None
    cleaned = stack["owner"].post("/sensitive/blobs/cleanup", json={})
    assert cleaned.status_code == 200
    assert cleaned.get_json() == {"cleaned": 1, "pending": 0}


def test_identical_key_registration_preserves_access(sensitive_stack):
    stack = sensitive_stack
    bad = stack["owner"].put("/sensitive/keys/me", json={
        "public_key": _b64(b"owner-public"), "fingerprint": "wrong", "algo": "x25519",
    })
    assert bad.status_code == 400
    _register(stack["owner"], b"owner-public", _fingerprint(b"owner-public"))
    _register(stack["recipient"], b"recipient-public", _fingerprint(b"recipient-public"))
    assert _upload(stack).status_code == 201
    assert _grant(stack).status_code == 201
    response = _register(stack["recipient"], b"recipient-public", _fingerprint(b"recipient-public"))
    assert response.status_code == 200
    assert response.get_json()["key_changed"] is False
    assert response.get_json()["removed_wraps"] == 0
    assert stack["recipient"].get(f"/sensitive/datasets/{stack['table']}").status_code == 200


def test_rotate_requires_all_current_recipients(sensitive_stack):
    stack = sensitive_stack
    _register(stack["owner"], b"owner-public", _fingerprint(b"owner-public"))
    _register(stack["recipient"], b"recipient-public", _fingerprint(b"recipient-public"))
    assert _upload(stack).status_code == 201
    assert _grant(stack).status_code == 201
    response = stack["owner"].post(f"/sensitive/datasets/{stack['table']}/rotate", json={
        "valid_until": "2027-02-28",
        "ciphertext": _b64(b"ciphertext-v2"),
        "wraps": [{"recipient_id": stack["owner_id"], "wrapped_key": _b64(b"owner-wrap-v2")}],
    })
    assert response.status_code == 409
    with stack["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                "SELECT key_version FROM _fd.sensitive_datasets WHERE dataset_id = %s",
                (stack["dataset_id"],),
            )
            assert cur.fetchone()[0] == 1


def test_migrations_can_run_twice(app):
    _apply_schema(app)

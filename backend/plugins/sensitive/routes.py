from contextlib import contextmanager
import json
import uuid

from flask import Blueprint, Response, g, jsonify, render_template, request, session

from kernel.audit import record
from kernel.auth import login_required
from kernel.errors import GenericExceptionHandler
from kernel.rbac import assert_can_modify_table, assert_can_read_table
from kernel.storage import delete_object, download_object, upload_stream

from .helpers import (
    algorithm,
    decode_bytes,
    encode_bytes,
    fingerprint,
    iso_date,
    positive_int,
    storage_key,
    text_list,
)


routes = Blueprint("sensitive_routes", __name__)
_BUCKET = "sensitive-blobs"
_MAX_CIPHERTEXT_BYTES = 50 * 1024 * 1024
_MAX_PUBLIC_KEY_BYTES = 1024
_MAX_WRAPPED_KEY_BYTES = 4096
_MAX_JSON_BYTES = 80 * 1024 * 1024
_MUTATION_LOCK_ID = 0x46534543


def _fail(message, status_code=400):
    raise GenericExceptionHandler(message, status_code=status_code, payload={"error": message})


@contextmanager
def _transaction():
    try:
        yield
    except Exception:
        g.db.rollback()
        raise


def _mutation_lock(cur):
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_MUTATION_LOCK_ID,))


def _json_object():
    if request.content_length and request.content_length > _MAX_JSON_BYTES:
        _fail("request body is too large", 413)
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        _fail("a JSON object is required")
    return body


def _required_bytes(body, names, max_bytes):
    for name in names:
        if name in body:
            try:
                return decode_bytes(body[name], name, max_bytes)
            except ValueError as exc:
                _fail(str(exc))
    _fail(f"{names[0]} is required")


def _version(value, field="key_version", default=1):
    try:
        return positive_int(value, field=field, default=default)
    except ValueError as exc:
        _fail(str(exc))


def _metadata(cur, table_name):
    cur.execute(
        "SELECT id, table_name, owner_id FROM _fd.metadata_tables "
        "WHERE table_name = %s LIMIT 1",
        (table_name,),
    )
    return cur.fetchone()


def _sensitive(cur, dataset_id, for_update=False):
    suffix = " FOR UPDATE" if for_update else ""
    cur.execute(
        "SELECT id, owner_id, dataset_id, column_names, storage_path, key_version, "
        "valid_until FROM _fd.sensitive_datasets WHERE dataset_id = %s" + suffix,
        (dataset_id,),
    )
    return cur.fetchone()


def _owner_only(cur, table_name):
    meta = _metadata(cur, table_name)
    if meta is None:
        _fail("dataset not found", 404)
    try:
        assert_can_modify_table(cur, table_name, g.user, g.role)
    except PermissionError:
        _fail("forbidden", 403)
    if str(meta[2]) != str(g.user):
        _fail("only the dataset owner can perform this operation", 403)
    return meta


def _owner_or_admin(cur, table_name):
    meta = _metadata(cur, table_name)
    if meta is None:
        _fail("dataset not found", 404)
    if g.role != "admin":
        try:
            assert_can_modify_table(cur, table_name, g.user, g.role)
        except PermissionError:
            _fail("forbidden", 403)
    if g.role != "admin" and str(meta[2]) != str(g.user):
        _fail("forbidden", 403)
    return meta


def _wrap(cur, dataset_id, key_version, recipient_id):
    cur.execute(
        "SELECT id, dataset_id, key_version, recipient_id, grant_user_id, "
        "wrapped_key, wrapped_by FROM _fd.sensitive_key_wraps "
        "WHERE dataset_id = %s AND key_version = %s AND recipient_id = %s",
        (dataset_id, key_version, recipient_id),
    )
    return cur.fetchone()


def _read_context(cur, table_name):
    meta = _metadata(cur, table_name)
    if meta is None:
        _fail("dataset not found", 404)
    try:
        assert_can_read_table(cur, table_name, g.user, g.role)
    except PermissionError:
        _fail("forbidden", 403)
    dataset = _sensitive(cur, meta[0])
    if dataset is None:
        _fail("sensitive dataset not found", 404)
    wrap = _wrap(cur, dataset[2], dataset[5], g.user)
    if wrap is None:
        _fail("sensitive access has not been granted", 403)
    return meta, dataset, wrap


def _public_key(cur, user_id):
    cur.execute(
        "SELECT user_id, public_key, fingerprint, algo FROM _fd.sensitive_user_keys "
        "WHERE user_id = %s",
        (user_id,),
    )
    return cur.fetchone()


def _key_response(row):
    return {
        "user_id": str(row[0]),
        "public_key": encode_bytes(row[1]),
        "public_key_base64": encode_bytes(row[1]),
        "fingerprint": row[2],
        "algo": row[3],
    }


def _resolve_recipient(cur, value):
    if not isinstance(value, dict):
        _fail("each wrap must be a JSON object")
    recipient_id = value.get("recipient_id") or value.get("user_id")
    email = value.get("email")
    if recipient_id is not None:
        try:
            recipient_id = str(uuid.UUID(str(recipient_id)))
        except (ValueError, AttributeError):
            _fail("recipient_id is invalid")
        cur.execute("SELECT id, email FROM auth.users WHERE id = %s", (recipient_id,))
    elif email is not None:
        if not isinstance(email, str) or not email.strip():
            _fail("email is invalid")
        cur.execute(
            "SELECT id, email FROM auth.users WHERE lower(email) = lower(%s) LIMIT 1",
            (email.strip(),),
        )
    else:
        _fail("recipient_id or email is required")
    row = cur.fetchone()
    if row is None:
        _fail("recipient not found", 404)
    return str(row[0]), row[1]


def _check_recipient_access(cur, dataset_id, recipient_id, owner_id):
    if str(recipient_id) == str(owner_id):
        return
    cur.execute(
        "SELECT role::text FROM _fd.user_roles WHERE user_id = %s", (recipient_id,)
    )
    role_row = cur.fetchone()
    cur.execute(
        "SELECT 1 FROM _fd.dataset_grants WHERE dataset_id = %s AND user_id = %s",
        (dataset_id, recipient_id),
    )
    grant = cur.fetchone()
    if grant is None or role_row is None or role_row[0] not in ("accessor", "admin"):
        _fail("recipient does not have normal dataset read access", 403)


def _wrap_input(cur, value, dataset, key_version):
    recipient_id, email = _resolve_recipient(cur, value)
    owner_id = dataset[1]
    _check_recipient_access(cur, dataset[2], recipient_id, owner_id)
    key = _public_key(cur, recipient_id)
    if key is None:
        _fail("recipient has not registered a public key", 409)
    supplied_fingerprint = value.get("recipient_fingerprint")
    if supplied_fingerprint is None:
        supplied_fingerprint = value.get("fingerprint")
    if supplied_fingerprint is not None and supplied_fingerprint != key[2]:
        _fail("recipient fingerprint does not match the registered key", 409)
    wrapped_key = _required_bytes(
        value, ("wrapped_key", "wrapped_key_base64"), _MAX_WRAPPED_KEY_BYTES
    )
    return {
        "recipient_id": recipient_id,
        "email": email,
        "fingerprint": key[2],
        "algo": key[3],
        "wrapped_key": wrapped_key,
        "key_version": key_version,
    }


def _dataset_response(meta, dataset, owner_email=None):
    # owner_id/owner_email let the local tool look up whose signature the
    # encrypted file must carry; it still checks that key against a fingerprint
    # the reader confirmed with the owner, so the server cannot vouch for itself.
    return {
        "id": str(dataset[0]),
        "dataset_id": dataset[2],
        "table": meta[1],
        "owner_id": str(meta[2]),
        "owner_email": owner_email,
        "key_version": dataset[5],
        "column_names": list(dataset[3]),
        "storage_path": dataset[4],
        "valid_until": dataset[6].isoformat() if dataset[6] else None,
    }


def _dataset_tables(cur, meta):
    """Names of every table one upload was stored in, in upload order.

    Core splits a wide file (over 1199 columns) into <name>_p1, <name>_p2, ...;
    the reader's tool needs all of them to rebuild the plain rows the owner
    signed. Names only: each table's contents still come through core's export,
    which checks the reader's access per table.
    """
    cur.execute(
        "SELECT table_name FROM _fd.metadata_tables "
        "WHERE owner_id = %s AND main_table = "
        "(SELECT main_table FROM _fd.metadata_tables WHERE id = %s) ORDER BY id",
        (meta[2], meta[0]),
    )
    tables = [row[0] for row in cur.fetchall()]
    return tables if meta[1] in tables else [meta[1]]


def _owner_email(cur, owner_id):
    cur.execute("SELECT email FROM auth.users WHERE id = %s", (owner_id,))
    row = cur.fetchone()
    return row[0] if row else None


def _recipient_response(wrap):
    return {
        "recipient_id": str(wrap[3]),
        "grant_user_id": str(wrap[4]) if wrap[4] is not None else None,
        "key_version": wrap[2],
        "wrapped_by": str(wrap[6]),
    }


def _queue_blob_removal(cur, owner_id, dataset_id, storage_path, key_version, reason):
    cur.execute(
        "INSERT INTO _fd.sensitive_blob_removals "
        "(owner_id, dataset_id, storage_path, key_version, reason) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (storage_path) DO NOTHING RETURNING id",
        (owner_id, dataset_id, storage_path, key_version, reason),
    )
    if cur.fetchone() is None:
        return False
    record(
        "sensitive_blob_removals",
        actor=g.user,
        action="create",
        after={
            "dataset_id": dataset_id,
            "storage_path": storage_path,
            "key_version": key_version,
            "reason": reason,
        },
    )
    return True


def _remove_blob_removal(cur, storage_path):
    cur.execute(
        "DELETE FROM _fd.sensitive_blob_removals WHERE storage_path = %s RETURNING id",
        (storage_path,),
    )
    if cur.fetchone() is not None:
        record(
            "sensitive_blob_removals",
            actor=g.user,
            action="delete",
            before={"storage_path": storage_path},
            after=None,
        )
    return True


@routes.put("/keys/me")
@login_required()
def register_key():
    body = _json_object()
    try:
        public_key = _required_bytes(
            body, ("public_key", "public_key_base64"), _MAX_PUBLIC_KEY_BYTES
        )
        canonical_fingerprint = fingerprint(None, public_key)
        supplied_fingerprint = body.get("fingerprint")
        if supplied_fingerprint not in (None, "") and supplied_fingerprint != canonical_fingerprint:
            raise ValueError("fingerprint does not match the public key")
        key_fingerprint = canonical_fingerprint
        key_algo = algorithm(body.get("algo"))
    except ValueError as exc:
        _fail(str(exc))
    key_changed = False
    removed = 0
    affected_datasets = []
    with _transaction():
        with g.db.cursor() as cur:
            _mutation_lock(cur)
            cur.execute(
                "SELECT public_key, fingerprint, algo FROM _fd.sensitive_user_keys "
                "WHERE user_id = %s FOR UPDATE",
                (g.user,),
            )
            before = cur.fetchone()
            if before is None:
                cur.execute(
                    "INSERT INTO _fd.sensitive_user_keys "
                    "(owner_id, user_id, public_key, fingerprint, algo) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (g.user, g.user, public_key, key_fingerprint, key_algo),
                )
                record(
                    "sensitive_user_keys",
                    actor=g.user,
                    action="create",
                    after={"user_id": str(g.user), "fingerprint": key_fingerprint, "algo": key_algo},
                )
            else:
                same_key = bytes(before[0]) == public_key
                same_algo = before[2] == key_algo
                same_fingerprint = before[1] == key_fingerprint
                if same_key and same_algo and same_fingerprint:
                    pass
                elif same_key and same_algo:
                    cur.execute(
                        "UPDATE _fd.sensitive_user_keys SET fingerprint = %s, updated_at = now() "
                        "WHERE user_id = %s",
                        (key_fingerprint, g.user),
                    )
                    record(
                        "sensitive_user_keys",
                        actor=g.user,
                        action="update",
                        before={"fingerprint": before[1], "algo": before[2]},
                        after={
                            "recipient_id": str(g.user),
                            "fingerprint": key_fingerprint,
                            "algo": key_algo,
                            "key_changed": False,
                            "fingerprint_changed": True,
                            "removed_wraps": 0,
                            "affected_datasets": [],
                        },
                    )
                else:
                    key_changed = True
                    cur.execute(
                        "UPDATE _fd.sensitive_user_keys SET public_key = %s, fingerprint = %s, "
                        "algo = %s, updated_at = now() WHERE user_id = %s",
                        (public_key, key_fingerprint, key_algo, g.user),
                    )
                    cur.execute(
                        "SELECT dataset_id, key_version, recipient_id, grant_user_id "
                        "FROM _fd.sensitive_key_wraps WHERE recipient_id = %s "
                        "ORDER BY dataset_id, key_version",
                        (g.user,),
                    )
                    wrap_rows = cur.fetchall()
                    affected_datasets = sorted({row[0] for row in wrap_rows})
                    for dataset_id, key_version, recipient_id, grant_user_id in wrap_rows:
                        record(
                            "sensitive_key_wraps",
                            actor=g.user,
                            action="delete",
                            before={
                                "dataset_id": dataset_id,
                                "key_version": key_version,
                                "recipient_id": str(recipient_id),
                                "grant_user_id": str(grant_user_id) if grant_user_id else None,
                            },
                            after={"reason": "key_changed", "new_fingerprint": key_fingerprint},
                        )
                    cur.execute(
                        "DELETE FROM _fd.sensitive_key_wraps WHERE recipient_id = %s",
                        (g.user,),
                    )
                    removed = cur.rowcount
                    record(
                        "sensitive_user_keys",
                        actor=g.user,
                        action="update",
                        before={"fingerprint": before[1], "algo": before[2]},
                        after={
                            "recipient_id": str(g.user),
                            "fingerprint": key_fingerprint,
                            "algo": key_algo,
                            "key_changed": True,
                            "removed_wraps": removed,
                            "affected_datasets": affected_datasets,
                        },
                    )
        g.db.commit()
    response = _key_response((g.user, public_key, key_fingerprint, key_algo))
    response.update({"key_changed": key_changed, "removed_wraps": removed})
    return jsonify(response)


@routes.get("/keys/<uuid:user_id>")
@login_required()
def get_key(user_id):
    with g.db.cursor() as cur:
        row = _public_key(cur, str(user_id))
    if row is None:
        _fail("public key not found", 404)
    return jsonify(_key_response(row))


@routes.post("/datasets/<table>")
@login_required("admin", "curator")
def upload_dataset(table):
    body = _json_object()
    try:
        columns = text_list(body.get("column_names", body.get("sensitive_columns")))
        key_version = _version(body.get("key_version"))
        valid_until = iso_date(body.get("valid_until"))
        ciphertext = _required_bytes(
            body, ("ciphertext", "blob_base64", "encrypted_file", "blob", "data"),
            _MAX_CIPHERTEXT_BYTES,
        )
    except ValueError as exc:
        _fail(str(exc))
    owner_wrap = body.get("owner_wrap") or {}
    if not isinstance(owner_wrap, dict):
        _fail("owner_wrap must be a JSON object")
    wrapped_source = owner_wrap if owner_wrap else body
    try:
        wrapped_key = _required_bytes(
            wrapped_source, ("wrapped_key", "wrapped_key_base64"), _MAX_WRAPPED_KEY_BYTES
        )
    except ValueError as exc:
        _fail(str(exc))
    uploaded_path = None
    committed = False
    try:
        with _transaction():
            with g.db.cursor() as cur:
                _mutation_lock(cur)
                meta = _owner_only(cur, table)
                dataset = _sensitive(cur, meta[0], for_update=True)
                if dataset is not None:
                    _fail("sensitive dataset already exists; use rotate", 409)
                owner_key = _public_key(cur, g.user)
                if owner_key is None:
                    _fail("register your public key before uploading", 409)
                supplied_fingerprint = owner_wrap.get("recipient_fingerprint")
                if supplied_fingerprint is None:
                    supplied_fingerprint = owner_wrap.get("fingerprint")
                if supplied_fingerprint is not None and supplied_fingerprint != owner_key[2]:
                    _fail("owner fingerprint does not match the registered key", 409)
                uploaded_path = upload_stream(
                    _BUCKET,
                    storage_key(meta[0], key_version),
                    ciphertext,
                    "application/octet-stream",
                )
                cur.execute(
                    "INSERT INTO _fd.sensitive_datasets "
                    "(owner_id, dataset_id, column_names, storage_path, key_version, "
                    "valid_until) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (g.user, meta[0], columns, uploaded_path, key_version, valid_until),
                )
                sensitive_id = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO _fd.sensitive_key_wraps "
                    "(owner_id, dataset_id, key_version, recipient_id, grant_user_id, "
                    "wrapped_key, wrapped_by) VALUES (%s, %s, %s, %s, NULL, %s, %s)",
                    (g.user, meta[0], key_version, g.user, wrapped_key, g.user),
                )
                record(
                    "sensitive_key_wraps",
                    actor=g.user,
                    action="create",
                    after={
                        "dataset_id": meta[0],
                        "key_version": key_version,
                        "recipient_id": str(g.user),
                        "grant_user_id": None,
                        "fingerprint": owner_key[2],
                        "owner_wrap": True,
                    },
                )
                record(
                    "sensitive_datasets",
                    actor=g.user,
                    action="create",
                    after={
                        "id": str(sensitive_id),
                        "dataset_id": meta[0],
                        "table": table,
                        "key_version": key_version,
                        "column_names": columns,
                        "storage_path": uploaded_path,
                        "valid_until": valid_until.isoformat(),
                    },
                )
            g.db.commit()
            committed = True
    except Exception:
        if uploaded_path is not None and not committed:
            try:
                delete_object(uploaded_path)
            except Exception:
                pass
        raise
    dataset = (sensitive_id, g.user, meta[0], columns, uploaded_path, key_version, valid_until)
    return jsonify(_dataset_response(meta, dataset)), 201


@routes.get("/datasets/<table>")
@login_required()
def get_dataset(table):
    with g.db.cursor() as cur:
        meta, dataset, _ = _read_context(cur, table)
        owner_email = _owner_email(cur, meta[2])
        tables = _dataset_tables(cur, meta)
    # Metadata only. The locked file itself comes from GET /datasets/<table>/file:
    # a storage link would name the address Flask uses (kong:8000 in Docker), which
    # a user's own computer cannot open.
    response = _dataset_response(meta, dataset, owner_email)
    response.pop("storage_path")
    response["tables"] = tables
    return jsonify(response)


@routes.get("/datasets/<table>/file")
@login_required()
def get_dataset_file(table):
    """Hand a key holder the locked (encrypted) file through Flask itself.

    The signed link from ``GET /datasets/<table>`` points at the storage address
    Flask uses; in Docker that is ``kong:8000``, which a user's own computer
    cannot open. The file is already encrypted, so passing it through Flask
    reveals nothing new. The version travels in a header so the tool can check
    it got the same version the metadata described (a rotation in between
    would otherwise pair a new file with old metadata).
    """
    with g.db.cursor() as cur:
        _, dataset, _ = _read_context(cur, table)
    data = download_object(dataset[4])
    if data is None:
        _fail("encrypted file is unavailable", 503)
    return Response(
        data,
        mimetype="application/octet-stream",
        headers={
            "X-Key-Version": str(dataset[5]),
            "Cache-Control": "no-store",
        },
    )


@routes.get("/datasets/<table>/wraps/me")
@login_required()
def get_my_wrap(table):
    with g.db.cursor() as cur:
        meta, dataset, wrap = _read_context(cur, table)
        owner_email = _owner_email(cur, meta[2])
    response = _dataset_response(meta, dataset, owner_email)
    response.pop("storage_path")
    response.update({
        "wrap_id": str(wrap[0]),
        "wrapped_key": encode_bytes(wrap[5]),
        "wrapped_key_base64": encode_bytes(wrap[5]),
        "wrap": _recipient_response(wrap),
    })
    return jsonify(response)


@routes.post("/datasets/<table>/wraps")
@login_required("admin", "curator")
def add_wrap(table):
    body = _json_object()
    with _transaction():
        with g.db.cursor() as cur:
            _mutation_lock(cur)
            meta = _owner_only(cur, table)
            dataset = _sensitive(cur, meta[0], for_update=True)
            if dataset is None:
                _fail("sensitive dataset not found", 404)
            key_version = _version(body.get("key_version"), default=dataset[5])
            if key_version != dataset[5]:
                _fail("dataset key version changed", 409)
            wrap_input = _wrap_input(cur, body, dataset, key_version)
            if str(wrap_input["recipient_id"]) == str(meta[2]):
                _fail("the owner wrap is created with the dataset", 400)
            if _wrap(cur, dataset[2], key_version, wrap_input["recipient_id"]) is not None:
                _fail("a wrap already exists for this recipient and key version", 409)
            cur.execute(
                "INSERT INTO _fd.sensitive_key_wraps "
                "(owner_id, dataset_id, key_version, recipient_id, grant_user_id, "
                "wrapped_key, wrapped_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    meta[2], dataset[2], key_version, wrap_input["recipient_id"],
                    wrap_input["recipient_id"], wrap_input["wrapped_key"], g.user,
                ),
            )
            record(
                "sensitive_key_wraps",
                actor=g.user,
                action="create",
                after={
                    "dataset_id": dataset[2],
                    "key_version": key_version,
                    "recipient_id": wrap_input["recipient_id"],
                    "grant_user_id": wrap_input["recipient_id"],
                    "fingerprint": wrap_input["fingerprint"],
                },
            )
        g.db.commit()
    return jsonify({
        "dataset_id": dataset[2],
        "table": table,
        "key_version": key_version,
        "recipient_id": wrap_input["recipient_id"],
        "email": wrap_input["email"],
        "fingerprint": wrap_input["fingerprint"],
        "grant_user_id": wrap_input["recipient_id"],
    }), 201


@routes.delete("/datasets/<table>/wraps/<uuid:user_id>")
@login_required("admin", "curator")
def revoke_wrap(table, user_id):
    with _transaction():
        with g.db.cursor() as cur:
            _mutation_lock(cur)
            meta = _owner_or_admin(cur, table)
            dataset = _sensitive(cur, meta[0], for_update=True)
            if dataset is None:
                _fail("sensitive dataset not found", 404)
            if str(user_id) == str(meta[2]):
                _fail("the owner wrap cannot be revoked separately", 400)
            cur.execute(
                "SELECT key_version, grant_user_id FROM _fd.sensitive_key_wraps "
                "WHERE dataset_id = %s AND recipient_id = %s",
                (dataset[2], str(user_id)),
            )
            wrap_rows = cur.fetchall()
            if not wrap_rows:
                _fail("sensitive wrap not found", 404)
            cur.execute(
                "DELETE FROM _fd.sensitive_key_wraps "
                "WHERE dataset_id = %s AND recipient_id = %s",
                (dataset[2], str(user_id)),
            )
            removed = cur.rowcount
            record(
                "sensitive_key_wraps",
                actor=g.user,
                action="delete",
                before={
                    "dataset_id": dataset[2],
                    "recipient_id": str(user_id),
                    "wraps": [
                        {
                            "key_version": key_version,
                            "grant_user_id": str(grant_user_id) if grant_user_id else None,
                        }
                        for key_version, grant_user_id in wrap_rows
                    ],
                },
                after={"removed": removed, "normal_grant_unchanged": True},
            )
        g.db.commit()
    return jsonify({
        "dataset_id": dataset[2],
        "recipient_id": str(user_id),
        "deleted": True,
        "normal_grant_unchanged": True,
    })


@routes.post("/datasets/<table>/rotate")
@login_required("admin", "curator")
def rotate_dataset(table):
    body = _json_object()
    try:
        ciphertext = _required_bytes(
            body, ("ciphertext", "blob_base64", "encrypted_file", "blob", "data"),
            _MAX_CIPHERTEXT_BYTES,
        )
    except ValueError as exc:
        _fail(str(exc))
    try:
        valid_until = iso_date(body.get("valid_until"))
    except ValueError as exc:
        _fail(str(exc))
    raw_wraps = body.get("wraps", body.get("wrapped_keys"))
    if isinstance(raw_wraps, dict):
        raw_wraps = [
            {"recipient_id": recipient_id, "wrapped_key": wrapped_key}
            for recipient_id, wrapped_key in raw_wraps.items()
        ]
    if not isinstance(raw_wraps, list) or not raw_wraps:
        _fail("wraps must be a non-empty list")
    columns = None
    if "column_names" in body or "sensitive_columns" in body:
        try:
            columns = text_list(body.get("column_names", body.get("sensitive_columns")))
        except ValueError as exc:
            _fail(str(exc))
    new_path = None
    committed = False
    old_blob_removed = False
    cleanup_recorded = False
    try:
        with _transaction():
            with g.db.cursor() as cur:
                _mutation_lock(cur)
                meta = _owner_only(cur, table)
                dataset = _sensitive(cur, meta[0], for_update=True)
                if dataset is None:
                    _fail("sensitive dataset not found", 404)
                previous = _version(
                    body.get("previous_key_version", body.get("current_key_version")),
                    field="previous_key_version",
                    default=dataset[5],
                )
                if previous != dataset[5]:
                    _fail("dataset key version changed", 409)
                new_version = _version(body.get("key_version"), default=dataset[5] + 1)
                if new_version != dataset[5] + 1:
                    _fail("key_version must be previous_key_version + 1", 409)
                cur.execute(
                    "SELECT recipient_id, key_version, grant_user_id "
                    "FROM _fd.sensitive_key_wraps WHERE dataset_id = %s "
                    "ORDER BY recipient_id, key_version",
                    (dataset[2],),
                )
                wrap_rows = cur.fetchall()
                current_recipients = {
                    str(row[0]) for row in wrap_rows if row[1] == dataset[5]
                }
                all_recipients = {str(row[0]) for row in wrap_rows}
                expected_recipients = current_recipients | {str(meta[2])}
                wrap_inputs = []
                seen = set()
                for raw_wrap in raw_wraps:
                    wrap_input = _wrap_input(cur, raw_wrap, dataset, new_version)
                    recipient = wrap_input["recipient_id"]
                    if recipient in seen:
                        _fail("duplicate recipient in rotate wraps", 409)
                    seen.add(recipient)
                    wrap_inputs.append(wrap_input)
                if seen != expected_recipients:
                    _fail("rotate wraps must match the current approved recipients", 409)
                if str(meta[2]) not in seen:
                    _fail("the owner wrap is required", 409)
                new_path = upload_stream(
                    _BUCKET,
                    storage_key(dataset[2], new_version),
                    ciphertext,
                    "application/octet-stream",
                )
                _queue_blob_removal(
                    cur, meta[2], dataset[2], dataset[4], dataset[5], "rotate"
                )
                for recipient_id, key_version, grant_user_id in wrap_rows:
                    record(
                        "sensitive_key_wraps",
                        actor=g.user,
                        action="delete",
                        before={
                            "dataset_id": dataset[2],
                            "key_version": key_version,
                            "recipient_id": str(recipient_id),
                            "grant_user_id": str(grant_user_id) if grant_user_id else None,
                        },
                        after={"reason": "rotate", "new_key_version": new_version},
                    )
                cur.execute(
                    "DELETE FROM _fd.sensitive_key_wraps WHERE dataset_id = %s",
                    (dataset[2],),
                )
                cur.execute(
                    "UPDATE _fd.sensitive_datasets SET storage_path = %s, key_version = %s, "
                    "column_names = %s, valid_until = %s, updated_at = now() "
                    "WHERE dataset_id = %s AND key_version = %s",
                    (new_path, new_version, columns or dataset[3], valid_until,
                     dataset[2], dataset[5]),
                )
                if cur.rowcount != 1:
                    _fail("dataset key version changed", 409)
                for wrap_input in wrap_inputs:
                    recipient = wrap_input["recipient_id"]
                    grant_user_id = None if recipient == str(meta[2]) else recipient
                    cur.execute(
                        "INSERT INTO _fd.sensitive_key_wraps "
                        "(owner_id, dataset_id, key_version, recipient_id, grant_user_id, "
                        "wrapped_key, wrapped_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (
                            meta[2], dataset[2], new_version, recipient, grant_user_id,
                            wrap_input["wrapped_key"], g.user,
                        ),
                    )
                    record(
                        "sensitive_key_wraps",
                        actor=g.user,
                        action="create",
                        after={
                            "dataset_id": dataset[2],
                            "key_version": new_version,
                            "recipient_id": recipient,
                            "grant_user_id": grant_user_id,
                            "fingerprint": wrap_input["fingerprint"],
                        },
                    )
                record(
                    "sensitive_datasets",
                    actor=g.user,
                    action="rotate",
                    before={
                        "dataset_id": dataset[2],
                        "key_version": dataset[5],
                        "storage_path": dataset[4],
                        "recipients": sorted(all_recipients),
                    },
                    after={
                        "dataset_id": dataset[2],
                        "previous_key_version": dataset[5],
                        "key_version": new_version,
                        "storage_path": new_path,
                        "valid_until": valid_until.isoformat(),
                        "recipients": [w["recipient_id"] for w in wrap_inputs],
                        "removed_recipients": sorted(all_recipients - seen),
                    },
                )
            g.db.commit()
            committed = True
    except Exception:
        if new_path is not None and not committed:
            try:
                delete_object(new_path)
            except Exception:
                pass
        raise
    try:
        old_blob_removed = delete_object(dataset[4])
    except Exception:
        old_blob_removed = False
    if old_blob_removed:
        try:
            with _transaction():
                with g.db.cursor() as cur:
                    _mutation_lock(cur)
                    _remove_blob_removal(cur, dataset[4])
                g.db.commit()
            cleanup_recorded = True
        except Exception:
            g.db.rollback()
    return jsonify({
        "dataset_id": dataset[2],
        "table": table,
        "previous_key_version": dataset[5],
        "key_version": new_version,
        "storage_path": new_path,
        "valid_until": valid_until.isoformat(),
        "recipients": [
            {"recipient_id": w["recipient_id"], "fingerprint": w["fingerprint"]}
            for w in wrap_inputs
        ],
        "old_blob_removed": old_blob_removed,
        "pending_cleanup": not old_blob_removed or not cleanup_recorded,
        **({} if old_blob_removed and cleanup_recorded else {
            "warning": "old encrypted file cleanup is queued for retry"
        }),
    })


@routes.delete("/datasets/<table>")
@login_required("admin", "curator")
def delete_dataset(table):
    blob_removed = False
    cleanup_recorded = False
    with _transaction():
        with g.db.cursor() as cur:
            _mutation_lock(cur)
            meta = _owner_or_admin(cur, table)
            dataset = _sensitive(cur, meta[0], for_update=True)
            if dataset is None:
                _fail("sensitive dataset not found", 404)
            cur.execute(
                "SELECT recipient_id, key_version, grant_user_id "
                "FROM _fd.sensitive_key_wraps WHERE dataset_id = %s",
                (dataset[2],),
            )
            wrap_rows = cur.fetchall()
            _queue_blob_removal(
                cur, meta[2], dataset[2], dataset[4], dataset[5], "delete"
            )
            for recipient_id, key_version, grant_user_id in wrap_rows:
                record(
                    "sensitive_key_wraps",
                    actor=g.user,
                    action="delete",
                    before={
                        "dataset_id": dataset[2],
                        "key_version": key_version,
                        "recipient_id": str(recipient_id),
                        "grant_user_id": str(grant_user_id) if grant_user_id else None,
                    },
                    after={"reason": "dataset_deleted"},
                )
            cur.execute(
                "DELETE FROM _fd.sensitive_datasets WHERE dataset_id = %s",
                (dataset[2],),
            )
            record(
                "sensitive_datasets",
                actor=g.user,
                action="delete",
                before={
                    "dataset_id": dataset[2],
                    "table": table,
                    "key_version": dataset[5],
                    "storage_path": dataset[4],
                },
                after=None,
            )
        g.db.commit()
    try:
        blob_removed = delete_object(dataset[4])
    except Exception:
        blob_removed = False
    if blob_removed:
        try:
            with _transaction():
                with g.db.cursor() as cur:
                    _mutation_lock(cur)
                    _remove_blob_removal(cur, dataset[4])
                g.db.commit()
            cleanup_recorded = True
        except Exception:
            g.db.rollback()
    return jsonify({
        "dataset_id": dataset[2],
        "table": table,
        "deleted": True,
        "blob_deleted": blob_removed,
        "pending_cleanup": not blob_removed or not cleanup_recorded,
    }), (200 if blob_removed else 503)


@routes.post("/blobs/cleanup")
@login_required("admin", "curator")
def cleanup_blobs():
    cleaned = 0
    pending = 0
    with _transaction():
        with g.db.cursor() as cur:
            _mutation_lock(cur)
            if g.role == "admin":
                cur.execute(
                    "SELECT storage_path FROM _fd.sensitive_blob_removals ORDER BY created_at"
                )
            else:
                cur.execute(
                    "SELECT storage_path FROM _fd.sensitive_blob_removals "
                    "WHERE owner_id = %s ORDER BY created_at",
                    (g.user,),
                )
            rows = cur.fetchall()
            for (storage_path,) in rows:
                try:
                    removed = delete_object(storage_path)
                except Exception:
                    removed = False
                if removed:
                    _remove_blob_removal(cur, storage_path)
                    cleaned += 1
                else:
                    pending += 1
        g.db.commit()
    return jsonify({"cleaned": cleaned, "pending": pending}), (200 if not pending else 503)


@routes.get("/datasets/<table>/recipients")
@login_required("admin", "curator")
def list_recipients(table):
    with g.db.cursor() as cur:
        meta = _owner_or_admin(cur, table)
        dataset = _sensitive(cur, meta[0])
        if dataset is None:
            _fail("sensitive dataset not found", 404)
        cur.execute("SELECT id, email FROM auth.users WHERE id = %s", (meta[2],))
        owner = cur.fetchone()
        cur.execute(
            "SELECT user_id FROM _fd.dataset_grants WHERE dataset_id = %s ORDER BY user_id",
            (dataset[2],),
        )
        grantees = [str(row[0]) for row in cur.fetchall()]
        people = [(str(owner[0]), owner[1], True)] + [
            (recipient, None, False) for recipient in grantees
        ]
        result = []
        for recipient_id, email, is_owner in people:
            if not is_owner:
                cur.execute("SELECT id, email FROM auth.users WHERE id = %s", (recipient_id,))
                person = cur.fetchone()
                if person is not None:
                    email = person[1]
            key = _public_key(cur, recipient_id)
            wrap = _wrap(cur, dataset[2], dataset[5], recipient_id)
            result.append({
                "user_id": recipient_id,
                "email": email,
                "kind": "owner" if is_owner else "grantee",
                "has_dataset_grant": not is_owner,
                "public_key": encode_bytes(key[1]) if key else None,
                "public_key_base64": encode_bytes(key[1]) if key else None,
                "fingerprint": key[2] if key else None,
                "algo": key[3] if key else None,
                "has_wrap": wrap is not None,
                "wrap": _recipient_response(wrap) if wrap else None,
            })
    return jsonify({"dataset_id": dataset[2], "table": table, "key_version": dataset[5], "recipients": result})


def _rotation_pending(cur, dataset_id, current_recipients):
    dataset_text = str(dataset_id)
    cur.execute(
        "SELECT id, resource, action, before_state, after_state FROM _fd.plugin_audit "
        "WHERE (resource = 'sensitive_key_wraps' AND "
        "(after_state->>'dataset_id' = %s OR before_state->>'dataset_id' = %s)) "
        "OR (resource = 'sensitive_datasets' AND action = 'rotate' "
        "AND after_state->>'dataset_id' = %s) "
        "OR (resource = 'sensitive_user_keys' AND action = 'update' "
        "AND after_state->'affected_datasets' @> %s::jsonb)",
        (dataset_text, dataset_text, dataset_text, json.dumps([dataset_id])),
    )
    rows = cur.fetchall()
    current = {str(recipient) for recipient in current_recipients}
    rotate_rows = [
        row for row in rows
        if row[1] == "sensitive_datasets" and row[2] == "rotate" and row[4]
    ]
    if not rotate_rows:
        recipients = set()
        for _, resource, action, before, after in rows:
            state = after or before or {}
            recipient = state.get("recipient_id")
            if resource == "sensitive_key_wraps" or (
                resource == "sensitive_user_keys" and action == "update"
            ):
                if recipient is not None:
                    recipients.add(str(recipient))
        return sorted(recipient for recipient in recipients if recipient not in current)
    latest_rotate = max(
        rotate_rows,
        key=lambda row: int((row[4] or {}).get("key_version", 0)),
    )
    latest_state = latest_rotate[4] or {}
    latest_version = int(latest_state.get("key_version", 0))
    eligible = {str(recipient) for recipient in latest_state.get("recipients", [])}
    for _, resource, action, _, after in rows:
        if resource != "sensitive_key_wraps" or action != "create" or not after:
            continue
        try:
            event_version = int(after.get("key_version", 0))
        except (TypeError, ValueError):
            continue
        recipient = after.get("recipient_id")
        if event_version >= latest_version and recipient is not None:
            eligible.add(str(recipient))
    return sorted(recipient for recipient in eligible if recipient not in current)


@routes.get("/ui")
@login_required()
def ui():
    datasets = []
    with g.db.cursor() as cur:
        if g.role == "admin":
            cur.execute(
                "SELECT d.dataset_id, m.table_name, d.column_names, d.key_version, d.owner_id "
                "FROM _fd.sensitive_datasets d JOIN _fd.metadata_tables m ON m.id = d.dataset_id "
                "ORDER BY m.table_name"
            )
            rows = cur.fetchall()
        elif g.role == "curator":
            cur.execute(
                "SELECT d.dataset_id, m.table_name, d.column_names, d.key_version, d.owner_id "
                "FROM _fd.sensitive_datasets d JOIN _fd.metadata_tables m ON m.id = d.dataset_id "
                "WHERE m.owner_id = %s ORDER BY m.table_name",
                (g.user,),
            )
            rows = cur.fetchall()
        elif g.role == "accessor":
            cur.execute(
                "SELECT d.dataset_id, m.table_name, d.column_names, d.key_version, d.owner_id "
                "FROM _fd.sensitive_datasets d JOIN _fd.metadata_tables m ON m.id = d.dataset_id "
                "WHERE m.owner_id = %s OR EXISTS (SELECT 1 FROM _fd.dataset_grants g "
                "WHERE g.dataset_id = m.id AND g.user_id = %s) ORDER BY m.table_name",
                (g.user, g.user),
            )
            rows = cur.fetchall()
        else:
            rows = []
        for row in rows:
            cur.execute(
                "SELECT w.recipient_id, k.fingerprint, k.algo, w.grant_user_id "
                "FROM _fd.sensitive_key_wraps w "
                "LEFT JOIN _fd.sensitive_user_keys k ON k.user_id = w.recipient_id "
                "WHERE w.dataset_id = %s AND w.key_version = %s ORDER BY w.recipient_id",
                (row[0], row[3]),
            )
            access = [
                {
                    "recipient_id": str(item[0]),
                    "fingerprint": item[1],
                    "algo": item[2],
                    "is_owner": str(item[0]) == str(row[4]),
                    "has_dataset_grant": item[3] is not None,
                }
                for item in cur.fetchall()
            ]
            cur.execute(
                "SELECT g.user_id FROM _fd.dataset_grants g "
                "JOIN _fd.user_roles r ON r.user_id = g.user_id "
                "WHERE g.dataset_id = %s AND r.role IN ('accessor', 'admin')",
                (row[0],),
            )
            expected_recipients = {str(item[0]) for item in cur.fetchall()}
            expected_recipients.add(str(row[4]))
            cur.execute(
                "SELECT 1 FROM _fd.plugin_audit "
                "WHERE resource = 'sensitive_user_keys' AND action = 'update' "
                "AND after_state->'affected_datasets' @> %s::jsonb LIMIT 1",
                (json.dumps([row[0]]),),
            )
            key_changed = (
                len(access) < len(expected_recipients)
                and cur.fetchone() is not None
            )
            rotation_recipients = _rotation_pending(
                cur, row[0], {item["recipient_id"] for item in access}
            )
            datasets.append({
                "dataset_id": row[0],
                "table": row[1],
                "column_names": list(row[2]),
                "key_version": row[3],
                "access": access,
                "key_changed": key_changed,
                "rotation_required": bool(rotation_recipients),
                "rotation_recipients": rotation_recipients,
            })
    return render_template(
        "sensitive/index.html",
        datasets=datasets,
        user_email=session.get("email"),
        current_path=request.path,
    )

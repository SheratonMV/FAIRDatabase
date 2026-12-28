import base64
import hashlib
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

from plugins.sensitive.routes import register_key
from src.exceptions import GenericExceptionHandler


def _b64(value):
    return base64.b64encode(value).decode("ascii")


def _fp(value):
    return "fairseal-v1:" + hashlib.sha256(value).hexdigest()


class _Cursor:
    def __init__(self, key_row=None, wrap_rows=None):
        self.key_row = key_row
        self.wrap_rows = list(wrap_rows or [])
        self.rowcount = 0
        self.queries = []
        self._one = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        text = str(query)
        self.queries.append(text)
        self._one = None
        self._rows = []
        if "pg_advisory_xact_lock" in text:
            return
        if "SELECT public_key, fingerprint, algo" in text:
            self._one = self.key_row
        elif "INSERT INTO _fd.sensitive_user_keys" in text:
            self.key_row = (params[2], params[3], params[4])
        elif "UPDATE _fd.sensitive_user_keys" in text:
            if len(params) == 4:
                self.key_row = (params[0], params[1], params[2])
            else:
                self.key_row = (self.key_row[0], params[0], self.key_row[2])
        elif "SELECT dataset_id, key_version, recipient_id, grant_user_id" in text:
            self._rows = list(self.wrap_rows)
        elif "DELETE FROM _fd.sensitive_key_wraps" in text:
            self.rowcount = len(self.wrap_rows)
            self.wrap_rows = []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commit = MagicMock()
        self.rollback = MagicMock()

    def cursor(self):
        return self._cursor


def _register(cursor, public_key, key_fingerprint):
    app = Flask(__name__)
    connection = _Connection(cursor)
    with app.test_request_context("/sensitive/keys/me", method="PUT", json={
        "public_key": _b64(public_key), "fingerprint": key_fingerprint, "algo": "x25519",
    }):
        g.db = connection
        g.user = "user"
        with patch("plugins.sensitive.routes.record"):
            return register_key.__wrapped__()


def test_identical_key_registration_is_a_noop():
    raw = b"public"
    cursor = _Cursor((raw, _fp(raw), "x25519"), [(1, 1, "user", None)])
    response = _register(cursor, raw, _fp(raw))
    assert response.get_json()["key_changed"] is False
    assert response.get_json()["removed_wraps"] == 0
    assert len(cursor.wrap_rows) == 1
    assert any("pg_advisory_xact_lock" in query for query in cursor.queries)


def test_new_key_revokes_old_wraps():
    old = b"old-public"
    new = b"new-public"
    cursor = _Cursor((old, _fp(old), "x25519"), [(1, 1, "user", None)])
    response = _register(cursor, new, _fp(new))
    assert response.get_json()["key_changed"] is True
    assert response.get_json()["removed_wraps"] == 1
    assert cursor.wrap_rows == []


def test_mismatched_fingerprint_is_rejected():
    cursor = _Cursor()
    with pytest.raises(GenericExceptionHandler) as exc:
        _register(cursor, b"public", "wrong")
    assert exc.value.status_code == 400

from unittest.mock import patch

from flask import Flask, g, session

from plugins.sensitive.routes import _rotation_pending, ui


class _Cursor:
    def __init__(self, audit=True, complete=False):
        self.audit = audit
        self.complete = complete
        self._rows = []
        self._one = None
        self.audit_params = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        text = str(query)
        if "FROM _fd.sensitive_datasets d JOIN" in text:
            self._rows = [(123, "example", ["diagnosis"], 1, "owner")]
        elif "FROM _fd.sensitive_key_wraps w" in text:
            recipients = [("owner", "owner-fp", "x25519", None)]
            if self.complete:
                recipients.append(("recipient", "new-fp", "x25519", "recipient"))
            self._rows = recipients
        elif "FROM _fd.dataset_grants g" in text:
            self._rows = [("recipient",)]
        elif "FROM _fd.plugin_audit" in text:
            self.audit_params = params
            self._one = (1,) if self.audit else None

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def _render(audit, complete):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    cursor = _Cursor(audit=audit, complete=complete)
    with app.test_request_context("/sensitive/ui"):
        g.db = _Connection(cursor)
        g.user = "owner"
        g.role = "curator"
        session["email"] = "owner@test.com"
        with (
            patch("plugins.sensitive.routes.render_template", side_effect=lambda _, **ctx: ctx),
            patch("plugins.sensitive.routes._rotation_pending", return_value=[]),
        ):
            return ui.__wrapped__(), cursor


def test_ui_marks_missing_regrant_after_key_reset():
    result, cursor = _render(audit=True, complete=False)
    assert result["datasets"][0]["key_changed"] is True
    assert cursor.audit_params == ("[123]",)


def test_ui_clears_notification_after_all_recipients_are_regranted():
    result, _ = _render(audit=True, complete=True)
    assert result["datasets"][0]["key_changed"] is False


class _AuditCursor:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, query, params=None):
        pass

    def fetchall(self):
        return self.rows


def _audit_row(row_id, resource, action, before=None, after=None):
    return (row_id, resource, action, before, after)


def test_rotation_pending_detects_grant_cascade_without_delete_audit():
    rows = [_audit_row(
        1, "sensitive_key_wraps", "create",
        after={"dataset_id": 123, "recipient_id": "recipient", "key_version": 1},
    )]
    assert _rotation_pending(_AuditCursor(rows), 123, []) == ["recipient"]


def test_rotation_pending_is_cleared_by_completed_rotation():
    rows = [
        _audit_row(1, "sensitive_key_wraps", "create", after={"dataset_id": 123, "recipient_id": "recipient", "key_version": 1}),
        _audit_row(2, "sensitive_key_wraps", "delete", before={"dataset_id": 123, "recipient_id": "recipient", "key_version": 1}),
        _audit_row(3, "sensitive_datasets", "rotate", after={"dataset_id": 123, "recipients": ["owner"], "key_version": 2}),
    ]
    assert _rotation_pending(_AuditCursor(rows), 123, ["owner"]) == []


def test_rotation_pending_detects_cascade_after_latest_rotation():
    rows = [_audit_row(
        1, "sensitive_datasets", "rotate",
        after={"dataset_id": 123, "recipients": ["owner", "recipient"], "key_version": 2},
    )]
    assert _rotation_pending(_AuditCursor(rows), 123, ["owner"]) == ["recipient"]


def test_rotation_pending_tracks_post_rotation_key_reset_and_regrant():
    rotate = _audit_row(
        1, "sensitive_datasets", "rotate",
        after={"dataset_id": 123, "recipients": ["owner", "recipient"], "key_version": 2},
    )
    reset = _audit_row(
        2, "sensitive_user_keys", "update",
        after={"recipient_id": "recipient", "affected_datasets": [123]},
    )
    assert _rotation_pending(_AuditCursor([rotate, reset]), 123, ["owner"]) == ["recipient"]
    regrant = _audit_row(
        3, "sensitive_key_wraps", "create",
        after={"dataset_id": 123, "recipient_id": "recipient", "key_version": 2},
    )
    assert _rotation_pending(_AuditCursor([rotate, reset, regrant]), 123, ["owner", "recipient"]) == []

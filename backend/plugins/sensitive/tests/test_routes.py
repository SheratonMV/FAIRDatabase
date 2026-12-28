from unittest.mock import patch

import pytest
from flask import Flask, g

from plugins.sensitive.routes import get_dataset, get_dataset_file
from src.exceptions import GenericExceptionHandler


class _Cursor:
    def __init__(self, wrap):
        self.wrap = wrap
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        text = str(query)
        if "SELECT table_name FROM _fd.metadata_tables" in text:
            self._all = [("example",), ("example_p2",)]
        elif "FROM _fd.metadata_tables" in text:
            self._one = (1, "example", "owner")
        elif "FROM _fd.sensitive_datasets" in text:
            self._one = (10, "owner", 1, ["diagnosis"], "private/path", 1,
                         __import__("datetime").date(2027, 1, 31))
        elif "FROM _fd.sensitive_key_wraps" in text:
            self._one = self.wrap
        elif "FROM auth.users" in text:
            self._one = ("owner@example.test",)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def _request(wrap):
    app = Flask(__name__)
    with app.test_request_context("/sensitive/datasets/example"):
        g.db = _Connection(_Cursor(wrap))
        g.user = "recipient"
        g.role = "accessor"
        with patch("plugins.sensitive.routes.assert_can_read_table"):
            return get_dataset.__wrapped__("example")


def test_dataset_read_returns_no_storage_link_or_path():
    # A storage link would name kong:8000 in Docker, unreachable from a user's
    # computer; the file comes from /datasets/<table>/file instead.
    wrap = (20, 1, 1, "recipient", "recipient", b"wrapped", "owner")
    response = _request(wrap)
    payload = response.get_json()
    assert not {"url", "signed_url", "expires_in", "storage_path"} & set(payload)
    # The tool needs to know whose signature to check.
    assert payload["owner_id"] == "owner"
    assert payload["owner_email"] == "owner@example.test"
    # Names of every table the upload was split into (not their contents).
    assert payload["tables"] == ["example", "example_p2"]
    # The owner-signed last day, so the reader's tool can check the signature.
    assert payload["valid_until"] == "2027-01-31"


def test_dataset_read_requires_a_current_wrap():
    with pytest.raises(GenericExceptionHandler) as exc:
        _request(None)
    assert exc.value.status_code == 403


def _file_request(wrap, data=b"locked-bytes"):
    app = Flask(__name__)
    with app.test_request_context("/sensitive/datasets/example/file"):
        g.db = _Connection(_Cursor(wrap))
        g.user = "recipient"
        g.role = "accessor"
        with patch("plugins.sensitive.routes.assert_can_read_table"):
            with patch("plugins.sensitive.routes.download_object", return_value=data) as fetch:
                response = get_dataset_file.__wrapped__("example")
                return response, fetch


def test_dataset_file_is_served_by_flask_not_a_storage_link():
    # The locked file comes through Flask, so the user's computer never needs
    # to reach the storage host (kong:8000 in Docker).
    wrap = (20, 1, 1, "recipient", "recipient", b"wrapped", "owner")
    response, fetch = _file_request(wrap)
    fetch.assert_called_once_with("private/path")
    assert response.status_code == 200
    assert response.get_data() == b"locked-bytes"
    assert response.mimetype == "application/octet-stream"
    assert response.headers["X-Key-Version"] == "1"


def test_dataset_file_requires_a_current_wrap():
    with pytest.raises(GenericExceptionHandler) as exc:
        _file_request(None)
    assert exc.value.status_code == 403


def test_dataset_file_missing_in_storage_is_503():
    wrap = (20, 1, 1, "recipient", "recipient", b"wrapped", "owner")
    with pytest.raises(GenericExceptionHandler) as exc:
        _file_request(wrap, data=None)
    assert exc.value.status_code == 503

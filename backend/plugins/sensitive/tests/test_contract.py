import base64
import os
import re

from flask import Flask

from kernel.loader import _violates_table_prefix
from plugins.sensitive.helpers import (
    decode_bytes,
    encode_bytes,
    fingerprint,
    positive_int,
    text_list,
)
from plugins.sensitive.plugin import PLUGIN
from plugins.sensitive.routes import routes


PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_manifest_declares_private_storage_and_navigation():
    assert PLUGIN.name == "sensitive"
    assert PLUGIN.url_prefix == "/sensitive"
    assert PLUGIN.table_prefix == "sensitive_"
    assert PLUGIN.nav == {"label": "Sensitive data", "icon": "lock"}
    bucket = PLUGIN.storage_buckets[0]
    assert bucket["id"] == "sensitive-blobs"
    assert bucket["public"] is False
    assert bucket["mime_whitelist"] == {"application/octet-stream"}
    assert bucket["size_limit"] > 0


def test_planned_routes_are_mounted():
    app = Flask(__name__)
    app.register_blueprint(routes, url_prefix="/sensitive")
    declared = {rule.rule for rule in app.url_map.iter_rules()}
    assert {
        "/sensitive/ui",
        "/sensitive/keys/me",
        "/sensitive/keys/<uuid:user_id>",
        "/sensitive/datasets/<table>",
        "/sensitive/datasets/<table>/wraps",
        "/sensitive/datasets/<table>/wraps/me",
        "/sensitive/datasets/<table>/wraps/<uuid:user_id>",
        "/sensitive/datasets/<table>/rotate",
        "/sensitive/datasets/<table>/recipients",
        "/sensitive/blobs/cleanup",
    } <= declared


def test_migration_respects_plugin_table_prefix():
    with open(os.path.join(PLUGIN_DIR, "sql/001_schema.sql"), encoding="utf-8") as handle:
        migration = handle.read()
    assert _violates_table_prefix(migration, PLUGIN.table_prefix) is None
    for table in ("sensitive_user_keys", "sensitive_datasets", "sensitive_key_wraps", "sensitive_blob_removals"):
        assert f"_fd.{table}" in migration


def test_server_modules_do_not_import_core_or_sibling_plugins():
    pattern = re.compile(r"^\s*(?:from|import)\s+(src|config|app|plugins)\b", re.MULTILINE)
    for name in ("plugin.py", "routes.py", "helpers.py"):
        with open(os.path.join(PLUGIN_DIR, name), encoding="utf-8") as handle:
            assert not pattern.search(handle.read()), name


def test_binary_and_input_helpers():
    raw = b"encrypted bytes"
    assert decode_bytes(encode_bytes(raw), "ciphertext", 100) == raw
    assert fingerprint(None, raw).startswith("fairseal-v1:")
    assert positive_int("2") == 2
    assert text_list(["diagnosis", "_fairseal_row"]) == ["diagnosis", "_fairseal_row"]


def test_invalid_binary_and_names_are_rejected():
    for value in ("", "not base64!", "YWJj"):
        try:
            decode_bytes(value, "ciphertext", 2)
        except ValueError:
            pass
        else:
            raise AssertionError(value)
    for value in ([], [""], ["a", "a"], "a"):
        try:
            text_list(value)
        except ValueError:
            pass
        else:
            raise AssertionError(value)

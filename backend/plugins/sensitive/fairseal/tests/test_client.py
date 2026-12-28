import base64

import pytest

from plugins.sensitive.fairseal.client import FairsealClient
from plugins.sensitive.fairseal.errors import CoreIntegrationError, ServerError


class Response:
    def __init__(self, status_code=200, payload=None, text="", content=b"", headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.content = content
        self.url = ""
        self.headers = headers or {}

    def json(self):
        return self._payload


class Session:
    def __init__(self):
        self.calls = []
        self.responses = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)

    def close(self):
        pass


def test_login_uses_form_csrf_and_session_timeout():
    session = Session()
    session.responses = [
        Response(text='<input name="csrf_token" value="token">'),
        Response(status_code=302),
    ]
    client = FairsealClient("https://example.test", "user@example.test", "login-secret", session=session)
    client.login()
    assert session.calls[0][2]["timeout"] == 30
    login = session.calls[1][2]
    assert login["data"]["csrf_token"] == "token"
    assert login["data"]["password"] == "login-secret"
    assert login["timeout"] == 30


def test_binary_fields_are_base64_and_deletes_send_empty_json():
    session = Session()
    session.responses = [Response(payload={}), Response(payload={}), Response(payload={})]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    client.register_public_key(b"public", "fairseal-v1:test")
    client.upload_dataset("table", ["secret"], b"encrypted", b"wrapped")
    client.revoke_wrap("table", "user-id")
    registered = session.calls[0][2]["json"]
    uploaded = session.calls[1][2]["json"]
    assert base64.b64decode(registered["public_key_base64"]) == b"public"
    assert base64.b64decode(uploaded["ciphertext"]) == b"encrypted"
    assert base64.b64decode(uploaded["wrapped_key"]) == b"wrapped"
    assert session.calls[2][2]["json"] == {}


def test_rotate_sends_versions_ciphertext_and_wrap_list():
    session = Session()
    session.responses = [Response(payload={})]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    client.rotate_dataset(
        "table",
        2,
        3,
        b"new ciphertext",
        [({"recipient_id": "recipient"}, b"new wrap")],
        column_names=["diagnosis"],
    )
    body = session.calls[0][2]["json"]
    assert body["previous_key_version"] == 2
    assert body["key_version"] == 3
    assert base64.b64decode(body["ciphertext"]) == b"new ciphertext"
    assert body["wraps"][0]["recipient_id"] == "recipient"
    assert base64.b64decode(body["wraps"][0]["wrapped_key"]) == b"new wrap"


def test_core_upload_returns_exact_physical_table_names():
    session = Session()
    session.responses = [
        Response(text='<input name="csrf_token" value="token">'),
        Response(payload={"status": "success", "tables": ["generated_p1", "generated_p2"]}),
    ]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    payload = client.upload_core_csv("logical.csv", b"_fairseal_row,patient\nrow,p\n")
    assert payload["tables"] == ["generated_p1", "generated_p2"]
    upload = session.calls[1][2]
    assert upload["files"]["file"][0] == "logical.csv"
    assert upload["timeout"] == 30


def test_core_raw_chunks_merge_on_row_tag():
    session = Session()
    session.responses = [
        Response(content=b"_fairseal_row,patient,age\nrow-1,hash-1,20\n"),
        Response(content=b"patient,_fairseal_row,diagnosis\nhash-1,row-1,a\n"),
    ]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    merged = client.download_core_tables(["generated_p1", "generated_p2"])
    assert merged["_fairseal_row"].tolist() == ["row-1"]
    assert merged["diagnosis"].tolist() == ["a"]
    assert session.calls[0][1].endswith("/dashboard/datasets/generated_p1/raw")
    assert session.calls[1][1].endswith("/dashboard/datasets/generated_p2/raw")


def test_login_redirect_back_to_login_is_rejected():
    session = Session()
    session.responses = [
        Response(text='<input name="csrf_token" value="token">'),
        Response(status_code=302, headers={"Location": "/auth/login?error=1"}),
    ]
    client = FairsealClient("https://example.test", "user@example.test", "bad", session=session)
    with pytest.raises(ServerError):
        client.login()


@pytest.mark.parametrize("refused_at", ["page", "password"])
def test_login_limit_is_reported_plainly(refused_at):
    """Flask turns away a 6th login-page visit within a minute (HTTP 429). The tool
    must say "too many logins", not "login failed", which reads like a wrong password."""
    session = Session()
    form = Response(text='<input name="csrf_token" value="token">')
    session.responses = (
        [Response(status_code=429)] if refused_at == "page"
        else [form, Response(status_code=429)]
    )
    client = FairsealClient("https://example.test", "user@example.test", "pw", session=session)
    with pytest.raises(ServerError, match="too many logins"):
        client.login()


def test_core_chunks_reject_different_row_sets():
    session = Session()
    session.responses = [
        Response(content=b"_fairseal_row,patient\nrow-1,hash-1\n"),
        Response(content=b"_fairseal_row,diagnosis\nrow-2,a\n"),
    ]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    with pytest.raises(CoreIntegrationError, match="different row sets"):
        client.download_core_tables(["generated_p1", "generated_p2"])


def test_fetch_downloads_through_the_server_not_the_storage_link():
    # The signed link may name a Docker-only host (kong:8000); it must not be used.
    session = Session()
    session.responses = [
        Response(payload={"key_version": 2, "signed_url": "http://kong:8000/x"}),
        Response(content=b"locked", headers={"X-Key-Version": "2"}),
    ]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    content, metadata = client.download_dataset("table")
    assert content == b"locked"
    assert metadata["key_version"] == 2
    assert session.calls[1][:2] == ("GET", "https://example.test/sensitive/datasets/table/file")
    assert all("kong" not in call[1] for call in session.calls)


def test_fetch_refuses_a_file_from_another_version():
    session = Session()
    session.responses = [
        Response(payload={"key_version": 2}),
        Response(content=b"locked", headers={"X-Key-Version": "3"}),
    ]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    with pytest.raises(ServerError, match="changed version"):
        client.download_dataset("table")


def test_fetch_download_failure_is_reported():
    session = Session()
    session.responses = [Response(payload={"key_version": 1}), Response(status_code=503)]
    client = FairsealClient("https://example.test", "u", "p", session=session)
    with pytest.raises(ServerError, match="could not download the encrypted dataset"):
        client.download_dataset("table")

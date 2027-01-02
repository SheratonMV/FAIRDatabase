"""Portable mode answers only requests addressed to 127.0.0.1 or localhost.

A web page can point its own domain at 127.0.0.1 so the browser sends its
requests here (DNS rebinding); those carry the page's domain in the Host
header and must be refused, whatever the port.
"""
import pytest

from app import create_app


@pytest.fixture
def client(portable_env, monkeypatch):
    monkeypatch.setenv("ENV", "testing")
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


@pytest.mark.parametrize("host", ["127.0.0.1:5000", "127.0.0.1:61234", "localhost",
                                  "LOCALHOST:8080"])
def test_local_names_pass_on_any_port(client, host):
    assert client.get("/", headers={"Host": host}).status_code != 400


@pytest.mark.parametrize("host", ["evil.example", "evil.example:5000",
                                  "127.0.0.1.evil.example:5000", "localhost.evil.example",
                                  "0.0.0.0:5000", ""])
def test_other_names_are_refused(client, host):
    assert client.get("/", headers={"Host": host}).status_code == 400


def test_docker_mode_has_no_host_check(monkeypatch):
    monkeypatch.delenv("FAIRDB_MODE", raising=False)
    monkeypatch.setenv("ENV", "testing")
    app = create_app()
    resp = app.test_client().get("/", headers={"Host": "fairdb.example.org"})
    assert resp.status_code != 400

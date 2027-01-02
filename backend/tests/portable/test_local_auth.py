"""Portable login: accounts in auth.users, passwords stored only as scrypt hashes."""
import psycopg2
import pytest

from portable import pg
from src.auth.backends import (
    InvalidCredentials,
    LocalAuth,
    UserExists,
    WeakPassword,
    get_auth_backend,
)

PW = "a-long-enough-password"


def test_backend_choice_follows_mode(monkeypatch):
    monkeypatch.delenv("FAIRDB_MODE", raising=False)
    assert type(get_auth_backend()).__name__ == "SupabaseAuth"
    monkeypatch.setenv("FAIRDB_MODE", "portable")
    assert type(get_auth_backend()).__name__ == "LocalAuth"


def test_sign_up_then_sign_in(db_conn):
    auth = LocalAuth(db_conn)
    uid = auth.create_user("Someone@Lab.org ", PW)
    assert auth.sign_in("someone@lab.org", PW) == uid
    assert auth.sign_in("  SOMEONE@lab.ORG", PW) == uid  # one account per address


def test_password_is_not_stored_in_clear(db_conn):
    LocalAuth(db_conn).create_user("a@lab.org", PW)
    with db_conn.cursor() as cur:
        cur.execute("SELECT encrypted_password FROM auth.users WHERE email = 'a@lab.org'")
        stored = cur.fetchone()[0]
    assert PW not in stored and stored.startswith("scrypt:")


def test_wrong_password_and_unknown_email_look_the_same(db_conn):
    auth = LocalAuth(db_conn)
    auth.create_user("a@lab.org", PW)
    with pytest.raises(InvalidCredentials) as wrong_pw:
        auth.sign_in("a@lab.org", PW + "x")
    with pytest.raises(InvalidCredentials) as unknown:
        auth.sign_in("nobody@lab.org", PW)
    assert str(wrong_pw.value) == str(unknown.value)


def test_duplicate_and_weak_passwords_refused(db_conn):
    auth = LocalAuth(db_conn)
    auth.create_user("a@lab.org", PW)
    with pytest.raises(UserExists):
        auth.create_user("A@LAB.org", PW)
    with pytest.raises(WeakPassword):
        auth.create_user("b@lab.org", "short")
    with pytest.raises(WeakPassword):
        auth.create_user("longaddress@lab.org", "LongAddress@lab.org")


def test_new_account_gets_least_privileged_role(db_conn):
    uid = LocalAuth(db_conn).create_user("a@lab.org", PW)
    with db_conn.cursor() as cur:
        cur.execute("SELECT role::text FROM _fd.user_roles WHERE user_id = %s", (uid,))
        assert cur.fetchone()[0] == "visualizer"


def test_list_and_delete(db_conn):
    auth = LocalAuth(db_conn)
    uid = auth.create_user("a@lab.org", PW)
    assert (uid, "a@lab.org") in auth.list_users()
    auth.delete_user(uid)
    assert auth.list_users() == []
    with pytest.raises(InvalidCredentials):
        auth.sign_in("a@lab.org", PW)


def test_database_refuses_wrong_password(portable_db):
    params = {**portable_db["params"], "password": "wrong"}
    with pytest.raises(psycopg2.OperationalError):
        psycopg2.connect(**params)


def test_database_only_listens_locally(portable_db):
    conf = (portable_db["pg_dir"] / "postgresql.conf").read_text()
    hba = (portable_db["pg_dir"] / "pg_hba.conf").read_text()
    assert "listen_addresses = '127.0.0.1'" in conf
    assert "unix_socket_directories = ''" in conf
    rules = [ln.split() for ln in hba.splitlines() if ln.strip() and not ln.startswith("#")]
    assert rules and all(r[0] == "host" and r[-1] == "scram-sha-256" for r in rules)
    assert {r[3] for r in rules} == {"127.0.0.1/32", "::1/128"}


def test_init_refuses_existing_cluster(portable_db):
    with pytest.raises(RuntimeError):
        pg.init_cluster(portable_db["pg_dir"], "postgres", "x", 1)

"""Portable mode has no public sign-up; the admin adds accounts on Admin > Users.

Anyone who can open the app (another account on the same computer, a web page
in the browser) could otherwise make an account and see the catalog.
"""
import pytest

from app import create_app
from src.auth.backends import LocalAuth

PW = "a-long-enough-password"


@pytest.fixture
def app(portable_env, portable_db, db_conn, monkeypatch):
    monkeypatch.setenv("ENV", "testing")
    app = create_app()
    app.config["TESTING"] = True
    p = portable_db["params"]
    app.config.update(POSTGRES_HOST=p["host"], POSTGRES_PORT=p["port"],
                      POSTGRES_USER=p["user"], POSTGRES_PASSWORD=p["password"],
                      POSTGRES_DB_NAME=p["dbname"])
    return app


def _login_as(client, user_id, email):
    with client.session_transaction() as s:
        s["user"], s["email"] = user_id, email


def _make_user(db_conn, email, role):
    uid = LocalAuth(db_conn).create_user(email, PW)
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, %s) "
                    "ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role", (uid, role))
    db_conn.commit()
    return uid


def _role_of(db_conn, email):
    with db_conn.cursor() as cur:
        cur.execute("SELECT r.role::text FROM auth.users u JOIN _fd.user_roles r "
                    "ON r.user_id = u.id WHERE u.email = %s", (email,))
        row = cur.fetchone()
    db_conn.commit()
    return row and row[0]


def test_sign_up_page_is_closed(app, db_conn):
    c = app.test_client()
    for resp in (c.get("/auth/register"),
                 c.post("/auth/register", data={"email": "x@lab.org", "password": PW})):
        assert resp.status_code == 302 and resp.headers["Location"].endswith("/auth/login")
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM auth.users")
        assert cur.fetchone()[0] == 0


def test_login_page_has_no_register_link(app):
    assert b"/auth/register" not in app.test_client().get("/auth/login").data


def test_admin_adds_user_with_role(app, db_conn):
    admin = _make_user(db_conn, "admin@lab.org", "admin")
    c = app.test_client()
    _login_as(c, admin, "admin@lab.org")
    assert b"Add user" in c.get("/admin/users").data
    resp = c.post("/admin/users", data={"email": "New@Lab.org", "password": PW,
                                        "role": "curator"})
    assert resp.status_code == 302
    assert _role_of(db_conn, "new@lab.org") == "curator"
    assert LocalAuth(db_conn).sign_in("new@lab.org", PW)


@pytest.mark.parametrize("form", [
    {"email": "weak@lab.org", "password": "short", "role": "visualizer"},
    {"email": "bad@lab.org", "password": PW, "role": "superuser"},
])
def test_admin_add_user_rejects_bad_input(app, db_conn, form):
    admin = _make_user(db_conn, "admin@lab.org", "admin")
    c = app.test_client()
    _login_as(c, admin, "admin@lab.org")
    c.post("/admin/users", data=form)
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM auth.users WHERE email = %s", (form["email"],))
        assert cur.fetchone()[0] == 0


def test_only_admin_can_add_users(app, db_conn):
    cur_id = _make_user(db_conn, "cur@lab.org", "curator")
    c = app.test_client()
    _login_as(c, cur_id, "cur@lab.org")
    assert c.post("/admin/users", data={"email": "y@lab.org", "password": PW,
                                        "role": "admin"}).status_code == 403
    assert _role_of(db_conn, "y@lab.org") is None

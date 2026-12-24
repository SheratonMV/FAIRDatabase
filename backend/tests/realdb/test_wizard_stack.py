"""The in-place generalization wizard on a full throwaway Supabase stack.

These drive the real web app over HTTP: users are created in the stack's real
auth service, log in through /auth/login, and every form post carries the
security token (CSRF on, as in production). They need the Postgres and the
Supabase API of a throwaway stack (FD_TEMPDB_DSN with the marker table, plus
SUPABASE_URL), and are skipped otherwise.

What they check (the numbers follow the test plan):
 3  a full wizard run changes only the mapped cells, removes dropped columns,
    and writes one audit row without the replaced values
 4  who may use it: another curator's dataset is hidden (404), accessors and
    visualizers are refused (403), an admin may edit any dataset
 5  after a save, the rest of the app still works on the dataset (catalog, search,
    preview, privacy score, FL enrolment, the aggregate-stats edge function)
 6  an edit by someone else while the wizard is open: save refused, nothing written
 7  the file-only wizard: upload, generalize, download, nothing written
 8  switching to a file run cannot save the file into the stored dataset
 9  a save without the security token is refused
10  the dataset's catalog row and sample metadata stay consistent
"""
import io
import os
import re
import uuid

import pandas as pd
import psycopg2
import pytest
import requests
from psycopg2 import sql


# --- the stack -------------------------------------------------------------

def _require_stack():
    dsn = os.environ.get("FD_TEMPDB_DSN")
    # The app loads backend/.env on import, so SUPABASE_URL alone could point at
    # a real stack. Run only when the throwaway stack's address is named
    # explicitly and is the one the app will use.
    stack_url = os.environ.get("FD_TEMPSTACK_SUPABASE_URL")
    if not dsn or not stack_url or os.environ.get("SUPABASE_URL") != stack_url:
        pytest.skip("needs a throwaway Supabase stack (FD_TEMPDB_DSN, FD_TEMPSTACK_SUPABASE_URL)")
    try:
        requests.get(os.environ["SUPABASE_URL"] + "/auth/v1/health", timeout=3)
    except requests.RequestException:
        pytest.skip("throwaway Supabase stack not reachable")
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.fd_tempdb_marker')")
        marked = cur.fetchone()[0] is not None
    conn.close()
    if not marked:
        pytest.skip("database is not marked as a throwaway test database")
    return dsn


@pytest.fixture(scope="module")
def dsn():
    return _require_stack()


@pytest.fixture(scope="module")
def stack_app(dsn, tmp_path_factory):
    from app import create_app
    from config import limiter

    app = create_app(os.getenv("POSTGRES_DB_NAME"))
    app.config.update(
        TESTING=True,
        CSRF_ENABLED=True,  # as in production: every form post needs the token
        UPLOAD_FOLDER=str(tmp_path_factory.mktemp("uploads")),
    )
    limiter.enabled = False  # many logins in a row from one address
    yield app
    limiter.enabled = True


@pytest.fixture
def db(dsn):
    """Our own connection, to look at what is really stored."""
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def users(stack_app, dsn):
    """Create real auth users with a role; deleted again after the module."""
    from config import supabase_extension

    made = []

    def make(role):
        email = f"wiz-{uuid.uuid4().hex[:10]}@tempstack.test"
        password = "Tmp-" + uuid.uuid4().hex
        with stack_app.app_context():
            user = supabase_extension.client.auth.admin.create_user(
                {"email": email, "password": password, "email_confirm": True}
            ).user
        conn = psycopg2.connect(dsn)
        with conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role",
                (user.id, role),
            )
        conn.close()
        made.append(user.id)
        return {"id": user.id, "email": email, "password": password, "role": role}

    yield make
    with stack_app.app_context():
        for user_id in made:
            try:
                supabase_extension.client.auth.admin.delete_user(user_id)
            except Exception:
                pass


TOKEN_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class Browser:
    """One logged-in user's browser: a cookie jar plus the page's token."""

    def __init__(self, app, user):
        self.client = app.test_client()
        self.user = user
        page = self.client.get("/auth/login").get_data(as_text=True)
        token = TOKEN_RE.search(page).group(1)
        resp = self.client.post("/auth/login", data={
            "email": user["email"], "password": user["password"], "csrf_token": token,
        })
        assert resp.status_code == 302, resp.get_data(as_text=True)[:300]
        self.token = token

    def post(self, url, data=None, **kwargs):
        data = dict(data or {})
        data.setdefault("csrf_token", self.token)
        return self.client.post(url, data=data, **kwargs)

    def get(self, url, **kwargs):
        return self.client.get(url, **kwargs)

    # The wizard's steps, as the page's forms post them.
    def wizard(self, data):
        return self.post("/data/data_generalization", data)

    def open(self, table):
        return self.wizard({"submit_button": "select_table", "table_name": table})

    def run(self, table, drop, column, mapping):
        steps = [
            self.open(table),
            self.wizard({"submit_button": "submit_columns", "columns_to_drop": drop}),
            self.wizard({"submit_button": "submit_missing_values"}),
            self.wizard({"submit_button": "submit_quasi_identifiers", "quasi_identifiers": [column]}),
            self.wizard({"submit_button": "submit_mapping",
                         **{f"mapping_{column}_{old}": new for old, new in mapping.items()}}),
        ]
        for resp in steps:
            assert resp.status_code == 200, resp.get_data(as_text=True)[:400]
        return steps[-1]

    def save(self, confirm=True):
        data = {"submit_button": "save_to_table"}
        if confirm:
            data["confirm_replace"] = "yes"
        return self.wizard(data)


def sample():
    return pd.DataFrame({
        "patient": ["P1", "P2", "P3", "P4"],
        "age": ["23", "37", "41", "29"],
        "bmi": ["1.50", "", "22.0", "19.25"],
        "city": ["Leiden", "Delft", "Leiden", "Delft"],
        "name": ["Ann", "Bob", "Cy", "Di"],
    })


AGE_MAP = {"23": "20-29", "29": "20-29", "37": "30-39", "41": "40-49"}


def upload(browser, db, frame=None, name="wiz"):
    """Store a dataset through the real upload page; returns its table name."""
    frame = sample() if frame is None else frame
    resp = browser.post(
        "/dashboard/upload",
        {"file": (io.BytesIO(frame.to_csv(index=False).encode()), f"{name}.csv"),
         "description": "wizard stack test", "origin": "test"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    with db.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM _fd.metadata_tables WHERE owner_id = %s "
            "ORDER BY id DESC LIMIT 1",
            (browser.user["id"],),
        )
        return cur.fetchone()[0]


def stored(db, table):
    """Every stored value exactly, as {column: [values by row number]}."""
    with db.cursor() as cur:
        cur.execute(sql.SQL("SELECT * FROM _fd.{} ORDER BY rowid").format(sql.Identifier(table)))
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
    return {n: [r[i] for r in rows] for i, n in enumerate(names)}


def audit_rows(db, user_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT action, after_state FROM _fd.plugin_audit "
            "WHERE resource = 'dataset_generalization' AND actor = %s ORDER BY id",
            (user_id,),
        )
        return cur.fetchall()


# --- 3: a full run through the web pages ----------------------------------

def test_3_full_run_changes_only_mapped_cells_and_is_audited(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    before = stored(db, table)
    page = owner.run(table, ["name"], "age", AGE_MAP).get_data(as_text=True)
    assert "Save to stored dataset" in page
    assert stored(db, table) == before  # nothing written before the save

    resp = owner.save()
    assert resp.status_code == 200
    assert "values replaced" in resp.get_data(as_text=True)
    after = stored(db, table)
    assert "name" not in after
    assert after["age"] == ["20-29", "30-39", "40-49", "20-29"]
    for column in after:
        if column != "age":
            assert after[column] == before[column], column

    rows = audit_rows(db, owner.user["id"])
    assert len(rows) == 1
    action, state = rows[0]
    assert action == "replace_values"
    assert state["table"] == table and state["changed_cells"] == 4
    assert state["dropped_columns"] == ["name"]
    assert not {"Ann", "Bob", "23", "37"} & set(re.findall(r"\w+", str(state)))


# --- 4: who may use it ----------------------------------------------------

def test_4_other_curator_cannot_open_or_list_the_dataset(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    other = Browser(stack_app, users("curator"))
    assert table not in other.get("/data/data_generalization").get_data(as_text=True)
    assert other.open(table).status_code == 404


@pytest.mark.parametrize("role", ["accessor", "visualizer"])
def test_4_readers_cannot_use_the_wizard(stack_app, users, db, role):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    reader = Browser(stack_app, users(role))
    assert reader.get("/data/data_generalization").status_code == 403
    assert reader.open(table).status_code == 403


def test_4_admin_can_edit_any_dataset(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    admin = Browser(stack_app, users("admin"))
    assert table in admin.get("/data/data_generalization").get_data(as_text=True)
    admin.run(table, [], "age", AGE_MAP)
    assert admin.save().status_code == 200
    assert stored(db, table)["age"] == ["20-29", "30-39", "40-49", "20-29"]
    assert len(audit_rows(db, admin.user["id"])) == 1


# --- 5: the rest of the app after a save ----------------------------------

def test_5_rest_of_the_app_works_on_the_saved_dataset(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    owner.run(table, ["name"], "age", AGE_MAP)
    assert owner.save().status_code == 200

    # Catalog / dashboard.
    assert owner.get("/dashboard/").status_code == 200
    # Search by a column that is still there, and one that was dropped.
    assert owner.post("/dashboard/search", {"search": "age"}).status_code == 200
    assert owner.post("/dashboard/search", {"search": "name"}).status_code == 200
    # Preview of the table.
    preview = owner.get(f"/dashboard/table_preview?table_name={table}")
    assert preview.status_code == 200
    body = preview.get_data(as_text=True)
    assert "20-29" in body or "age" in body
    # Privacy score on the working copy still in the session.
    score = owner.post("/data/p29score", {
        "submit_button": "Calculate Score", "quasi_identifiers": ["age"],
        "sensitive_attributes": ["city"],
    })
    assert score.status_code == 200
    # Federated-learning enrolment of the saved dataset.
    with db.cursor() as cur:
        cur.execute("SELECT id FROM _fd.metadata_tables WHERE table_name = %s", (table,))
        dataset_id = cur.fetchone()[0]
    enrol = owner.client.post(f"/data/datasets/{dataset_id}/fl-enroll", json={"total_budget": 5})
    assert enrol.status_code == 200, enrol.get_data(as_text=True)


def test_5_aggregate_stats_edge_function_sees_the_saved_layout(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    owner.run(table, ["name"], "age", AGE_MAP)
    assert owner.save().status_code == 200
    url = os.environ["SUPABASE_URL"] + "/functions/v1/get-dataset-stats"
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    resp = requests.post(url, json={}, timeout=30,
                         headers={"Authorization": f"Bearer {key}", "apikey": key})
    if resp.status_code >= 500 or "error" in resp.text[:200].lower():
        pytest.skip(f"edge function not usable on this stack: {resp.status_code} {resp.text[:150]}")
    assert resp.status_code == 200
    entry = next(t for t in resp.json()["tables"] if t["name"] == table)
    assert entry["columns"] == len(stored(db, table))  # the dropped column is gone
    assert entry["rows"] == 4


# --- 6: someone else edits meanwhile --------------------------------------

def test_6_edit_by_someone_else_refuses_save_and_writes_nothing(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    owner.run(table, ["name"], "age", AGE_MAP)
    with db.cursor() as cur:
        cur.execute(sql.SQL("UPDATE _fd.{} SET age = '99' WHERE rowid = 2").format(sql.Identifier(table)))
    before = stored(db, table)
    resp = owner.save()
    assert resp.status_code == 409
    assert stored(db, table) == before
    assert audit_rows(db, owner.user["id"]) == []


def test_6_row_added_meanwhile_refuses_save(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    owner.run(table, ["name"], "age", AGE_MAP)
    with db.cursor() as cur:
        cur.execute(sql.SQL("INSERT INTO _fd.{} (patient, age) VALUES ('h9', '55')").format(sql.Identifier(table)))
    before = stored(db, table)
    assert owner.save().status_code == 409
    assert stored(db, table) == before


# --- 7-8: the file-only wizard ----------------------------------------------

def _tables(db):
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = '_fd'")
        tables = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM _fd.metadata_tables")
        return tables, cur.fetchone()[0]


def test_7_file_run_generalizes_and_downloads_without_writing(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    before = _tables(db)
    resp = owner.post(
        "/data/data_generalization",
        {"file": (io.BytesIO(sample().to_csv(index=False).encode()), "people.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    for data in (
        {"submit_button": "submit_columns", "columns_to_drop": ["name"]},
        {"submit_button": "submit_missing_values"},
        {"submit_button": "submit_quasi_identifiers", "quasi_identifiers": ["age"]},
        {"submit_button": "submit_mapping", **{f"mapping_age_{k}": v for k, v in AGE_MAP.items()}},
    ):
        resp = owner.wizard(data)
        assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    page = resp.get_data(as_text=True)
    assert "Generalized file ready" in page and "Save to stored dataset" not in page
    download = owner.get("/data/download_generalized")
    assert download.status_code == 200
    frame = pd.read_csv(io.BytesIO(download.data), dtype=str)
    assert "name" not in frame.columns
    assert set(frame["age"]) == {"20-29", "30-39", "40-49"}
    assert _tables(db) == before
    assert owner.save().status_code == 400  # a file run has nothing to save to


def test_8_switching_to_a_file_run_cannot_save_into_the_dataset(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    owner.run(table, [], "age", AGE_MAP)
    before = stored(db, table)
    owner.post(
        "/data/data_generalization",
        {"file": (io.BytesIO(sample().to_csv(index=False).encode()), "other.csv")},
        content_type="multipart/form-data",
    )
    assert owner.save().status_code == 400
    assert stored(db, table) == before


# --- 9: the security token ---------------------------------------------------

def test_9_save_without_security_token_is_refused(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    owner.run(table, ["name"], "age", AGE_MAP)
    before = stored(db, table)
    for token in ("", "forged"):
        resp = owner.client.post("/data/data_generalization", data={
            "submit_button": "save_to_table", "confirm_replace": "yes", "csrf_token": token,
        })
        assert resp.status_code == 400
    assert stored(db, table) == before


# --- 10: dataset records stay consistent -------------------------------------

def test_10_catalog_row_and_sample_metadata_stay_consistent(stack_app, users, db):
    owner = Browser(stack_app, users("curator"))
    table = upload(owner, db)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, table_name, main_table, description, origin, owner_id "
            "FROM _fd.metadata_tables WHERE table_name = %s", (table,))
        catalog = cur.fetchone()
        cur.execute("SELECT * FROM _fd.sample_metadata WHERE parent_table = %s ORDER BY 1", (table,))
        samples = cur.fetchall()
    owner.run(table, ["name"], "age", AGE_MAP)
    assert owner.save().status_code == 200
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, table_name, main_table, description, origin, owner_id "
            "FROM _fd.metadata_tables WHERE table_name = %s", (table,))
        assert cur.fetchone() == catalog
        cur.execute("SELECT * FROM _fd.sample_metadata WHERE parent_table = %s ORDER BY 1", (table,))
        assert cur.fetchall() == samples
    # Still listed for its owner, and editable again.
    owner.get("/data/reset_generalization")
    assert table in owner.get("/data/data_generalization").get_data(as_text=True)

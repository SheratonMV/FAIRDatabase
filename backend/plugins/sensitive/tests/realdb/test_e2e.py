"""fairseal end to end on synthetic patients, against a real (throwaway) Postgres.

What runs for real: the fairseal tool's own code (key making, privacy filter,
splitting, encryption, signing, granting, fetching), the `sensitive` plugin's
routes, core's upload route and core's CSV export, all on a real Postgres with the
real schema. What is replaced: the browser login (each user's session is set
directly) and Supabase Storage (an in-memory dict holds the encrypted files), so
these tests need only run_tempdb_tests.sh, not the full stack.

Run:  backend/tests/realdb/run_tempdb_tests.sh plugins/sensitive/tests/realdb/test_e2e.py
"""
import os
import datetime
import hashlib
import io
import uuid
from unittest.mock import patch
from urllib.parse import urlsplit

import numpy as np
import pandas as pd
import pytest
from flask import Flask, g, request, session
from psycopg2 import sql

from plugins.sensitive.fairseal import crypto
from plugins.sensitive.fairseal.client import FairsealClient
from plugins.sensitive.fairseal.dataset import read_csv
from plugins.sensitive.fairseal.errors import FairsealError, ServerError
from plugins.sensitive.fairseal.operations import FairsealOperations
from plugins.sensitive.fairseal.storage import FairsealStore


SENSITIVE = ["diagnosis", "hiv_status"]
QUASI = ["age_band", "sex", "region"]


# --- synthetic data ----------------------------------------------------------

def synthetic_patients(n=400, seed=7, extra_taxa=0):
    """Patients with a few common crowds (age band x sex x region) and a tail of
    rare ones, so the k rule has something to remove. Secret values carry a
    marker ("SECRET-") so a leak is easy to spot in a database dump."""
    rng = np.random.default_rng(seed)
    age = rng.choice(["20-29", "30-39", "40-49", "50-59"], n, p=[.3, .3, .25, .15])
    sex = rng.choice(["F", "M"], n)
    region = rng.choice(["Leiden", "Delft", "Utrecht", "Texel"], n, p=[.4, .35, .2, .05])
    frame = pd.DataFrame({
        "patient_id": [f"PAT{i:05d}" for i in range(n)],
        "age_band": age,
        "sex": sex,
        "region": region,
        "bmi": np.round(rng.normal(24, 3, n), 1),
        "bacteroides": np.round(rng.random(n), 4),
        "prevotella": np.round(rng.random(n), 4),
        "diagnosis": rng.choice(
            ["SECRET-IBD", "SECRET-T2D", "SECRET-healthy", "SECRET-CRC"], n),
        "hiv_status": rng.choice(["SECRET-HIVpos", "SECRET-HIVneg"], n, p=[.2, .8]),
    })
    for i in range(extra_taxa):
        frame[f"taxon_{i:04d}"] = np.round(rng.random(n), 3)
    return frame


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


# --- a Flask app with core upload/export and the sensitive plugin -------------

class MemoryStorage:
    """Stands in for Supabase Storage: path -> bytes."""

    def __init__(self):
        self.blobs = {}

    def upload_stream(self, bucket, key, fileobj, content_type, **_):
        # The real storage client (storage3) takes raw bytes, an open file or a
        # path; an in-memory buffer (io.BytesIO) raises TypeError there, so the
        # stand-in refuses anything but bytes instead of hiding the mismatch.
        if not isinstance(fileobj, bytes):
            raise TypeError(f"storage expects bytes, got {type(fileobj).__name__}")
        path = f"{bucket}/{key}"
        self.blobs[path] = fileobj
        return path

    def download_object(self, path):
        return self.blobs.get(path)

    def delete_object(self, path):
        return self.blobs.pop(path, None) is not None


class _Response:
    def __init__(self, flask_response, url):
        self.status_code = flask_response.status_code
        self.content = flask_response.get_data()
        self.text = self.content.decode("utf-8", "replace")
        self.headers = dict(flask_response.headers)
        self.url = url
        self._flask = flask_response

    def json(self):
        return self._flask.get_json(silent=True)


class FlaskSession:
    """What FairsealClient expects from requests.Session, served by the Flask
    test client of one logged-in user."""

    def __init__(self, test_client, storage, user_id, email):
        self.client = test_client
        self.storage = storage
        # Who is logged in travels in a header that the test app turns into the
        # session (stands in for /auth/login; no cookie to lose between requests).
        self.headers = {"X-Test-User": user_id, "X-Test-Email": email}

    def request(self, method, url, json=None, timeout=None, **_):
        path = urlsplit(url).path
        response = self.client.open(path, method=method, json=json, headers=self.headers)
        return _Response(response, url)

    def get(self, url, timeout=None, **_):
        if url.startswith("mem://"):
            data = self.storage.blobs.get(url[len("mem://"):])
            response = type("R", (), {})()
            response.status_code = 200 if data is not None else 404
            response.content = data or b""
            return response
        return self.request("GET", url)

    def post(self, url, data=None, files=None, timeout=None, **_):
        form = dict(data or {})
        for field, (name, content, _mime) in (files or {}).items():
            form[field] = (io.BytesIO(content), name)
        response = self.client.post(
            urlsplit(url).path, data=form, content_type="multipart/form-data",
            headers=self.headers)
        return _Response(response, url)

    def close(self):
        pass


@pytest.fixture
def stack(conn, make_user, tmp_path):
    from src.dashboard.routes import routes as dashboard_routes
    from plugins.sensitive.routes import routes as sensitive_routes

    schema_sql = os.path.join(os.path.dirname(__file__), "..", "..", "sql", "001_schema.sql")
    with open(schema_sql, encoding="utf-8") as handle:
        with conn.cursor() as cur:
            cur.execute(handle.read())
    conn.commit()

    app = Flask(__name__)
    app.secret_key = "tempdb"
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    (tmp_path / "uploads").mkdir()
    app.register_blueprint(dashboard_routes, url_prefix="/dashboard")
    app.register_blueprint(sensitive_routes, url_prefix="/sensitive")

    from src.exceptions import GenericExceptionHandler

    # Same as app.py: a refusal becomes its JSON status (403/404/409), not a 500.
    @app.errorhandler(GenericExceptionHandler)
    def _refusal(exc):
        return exc.to_dict(), exc.status_code

    # login_required sends logged-out callers here; a stub keeps that a plain 302.
    app.add_url_rule("/", "main_routes.index", lambda: "index")

    @app.before_request
    def _db():
        g.db = conn
        if request.headers.get("X-Test-User"):
            session["user"] = request.headers["X-Test-User"]
            session["email"] = request.headers["X-Test-Email"]

    @app.teardown_request
    def _end(_exc):
        conn.rollback()

    storage = MemoryStorage()
    patches = [
        patch("plugins.sensitive.routes.upload_stream", storage.upload_stream),
        patch("plugins.sensitive.routes.download_object", storage.download_object),
        patch("plugins.sensitive.routes.delete_object", storage.delete_object),
    ]
    for item in patches:
        item.start()

    def person(role, label):
        user_id = make_user(role)
        with conn.cursor() as cur:
            cur.execute("SELECT email FROM auth.users WHERE id = %s", (user_id,))
            email = cur.fetchone()[0]
        conn.rollback()
        client = FairsealClient("http://fd.test", email, "login-pw")
        client.session = FlaskSession(app.test_client(), storage, user_id, email)
        client._fresh_core_token = lambda path: "no-csrf-in-test-app"
        answers = []
        ops = FairsealOperations(
            client, FairsealStore(tmp_path / label),
            input_fn=lambda prompt: answers.pop(0) if answers else "y",
            output_fn=lambda line: None,
        )
        ops.init(f"key-pw-{label}")
        return {"id": user_id, "email": email, "ops": ops, "pw": f"key-pw-{label}",
                "answers": answers, "label": label}

    yield {"conn": conn, "storage": storage, "person": person, "tmp": tmp_path}
    for item in patches:
        item.stop()


def grant_normal_access(conn, owner, reader, tables):
    with conn.cursor() as cur:
        for table in tables:
            cur.execute(
                "INSERT INTO _fd.dataset_grants (dataset_id, user_id, granted_by) "
                "SELECT id, %s, %s FROM _fd.metadata_tables WHERE table_name = %s",
                (reader["id"], owner["id"], table),
            )
    conn.commit()


def days_from_now(days):
    return (datetime.date.today() + datetime.timedelta(days=days)).isoformat()


def move_clock(monkeypatch, days):
    """Pretend today is `days` from now (UTC), as the fairseal tool sees it."""
    later = datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=days)
    monkeypatch.setattr("plugins.sensitive.fairseal.expiry._today", lambda: later)


def reader_fp(conn, person):
    with conn.cursor() as cur:
        cur.execute("SELECT fingerprint FROM _fd.sensitive_user_keys WHERE user_id = %s",
                    (person["id"],))
        value = cur.fetchone()[0]
    conn.rollback()
    return value


def owner_upload(owner, frame, name, k=5, l=0.0, t=0.9, until_days=30):
    owner["ops"].upload(
        frame.to_csv(index=False).encode(), name, SENSITIVE, owner["pw"],
        quasi_identifiers=QUASI, k_threshold=k, l_threshold=l, t_threshold=t,
        valid_until=days_from_now(until_days),
    )
    return owner["ops"].store.resolve_dataset(name)


def fetch(person, name, tmp, **kwargs):
    out = tmp / f"{person['label']}-{uuid.uuid4().hex[:6]}.csv"
    person["ops"].fetch(name, person["pw"], out, **kwargs)
    return pd.read_csv(out, dtype=str, keep_default_na=False)


# --- the tests -----------------------------------------------------------------

def test_e2e_upload_grant_fetch_revoke_rotate(stack):
    conn, tmp = stack["conn"], stack["tmp"]
    owner = stack["person"]("curator", "owner")
    reader = stack["person"]("accessor", "reader")
    bystander = stack["person"]("accessor", "bystander")
    frame = synthetic_patients()
    name = f"e2e_{uuid.uuid4().hex[:8]}"

    table, tables = owner_upload(owner, frame, name)

    # 1. Privacy filter: every kept crowd has at least k=5 rows.
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT * FROM _fd.{}").format(sql.Identifier(table)))
        cols = [d[0] for d in cur.description]
        stored = pd.DataFrame(cur.fetchall(), columns=cols)
    conn.rollback()
    crowd_sizes = stored.groupby(QUASI).size()
    print(f"\nrows: {len(frame)} uploaded file, {len(stored)} kept after k/l/t; "
          f"{len(crowd_sizes)} crowds, smallest {crowd_sizes.min()}")
    assert crowd_sizes.min() >= 5
    assert 0 < len(stored) < len(frame)

    # 2. The plain table holds no secret column and no secret value.
    assert not set(SENSITIVE) & set(stored.columns)
    assert not stored.astype(str).apply(lambda c: c.str.contains("SECRET-")).any().any()

    # 3. Reader with normal access but no locked key is refused.
    grant_normal_access(conn, owner, reader, tables)
    grant_normal_access(conn, owner, bystander, tables)
    with pytest.raises(ServerError, match="403"):
        fetch(reader, table, tmp)

    # 4. Owner grants; reader fetches and gets back exactly the original values.
    owner["ops"].grant(name, reader["email"], owner["pw"], assume_yes=True)
    got = fetch(reader, table, tmp)
    expected = frame.astype(str).copy()
    expected["patient_id"] = expected["patient_id"].map(sha)
    expected = expected.set_index("patient_id").loc[got["patient_id"]]
    got_indexed = got.set_index("patient_id")[expected.columns]
    mismatches = (got_indexed != expected).sum().sum()
    print(f"reader fetched {len(got)} rows, {mismatches} cells differ from the original")
    assert len(got) == len(stored) and mismatches == 0
    assert set(got.columns) == set(frame.columns)  # no rowid, no row tag

    # 5. A bystander (normal access, never granted) cannot fetch.
    with pytest.raises(ServerError, match="403"):
        fetch(bystander, table, tmp)

    # 6. Revoke with a new dataset key: reader is out, owner still reads.
    owner["ops"].revoke(name, reader["email"], key_password=owner["pw"], rotate=True,
                        valid_until=days_from_now(60))
    with pytest.raises(ServerError, match="403"):
        fetch(reader, table, tmp)
    assert len(fetch(owner, name, tmp)) == len(stored)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT key_version FROM _fd.sensitive_datasets d JOIN _fd.metadata_tables m "
            "ON m.id = d.dataset_id WHERE m.table_name = %s", (table,))
        assert cur.fetchone()[0] == 2
    conn.rollback()
    assert len(stack["storage"].blobs) == 1  # old encrypted file removed


def test_e2e_server_cannot_alter_pairing_or_forge_values(stack):
    conn, tmp, storage = stack["conn"], stack["tmp"], stack["storage"]
    owner = stack["person"]("curator", "owner")
    reader = stack["person"]("accessor", "reader")
    name = f"tamper_{uuid.uuid4().hex[:8]}"
    table, tables = owner_upload(owner, synthetic_patients(seed=11), name)
    grant_normal_access(conn, owner, reader, tables)
    owner["ops"].grant(name, reader["email"], owner["pw"], assume_yes=True)
    assert len(fetch(reader, table, tmp)) > 0

    # a. Server edits one plain value: reader refuses everything.
    with conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE _fd.{} SET bmi = '99.9' WHERE rowid = 1").format(
            sql.Identifier(table)))
    conn.commit()
    with pytest.raises(FairsealError, match="1 of .* plain rows differ"):
        fetch(reader, table, tmp)

    # b. Owner reviews and re-signs (prune); reader reads again.
    owner["ops"].prune(name, owner["pw"], valid_until=days_from_now(60))
    assert len(fetch(reader, table, tmp)) > 0

    # c. Server swaps the row tags of two patients: refused.
    with conn.cursor() as cur:
        cur.execute(sql.SQL(
            "UPDATE _fd.{t} a SET _fairseal_row = b._fairseal_row FROM _fd.{t} b "
            "WHERE (a.rowid, b.rowid) IN ((1, 2), (2, 1))").format(t=sql.Identifier(table)))
    conn.commit()
    with pytest.raises(FairsealError, match="plain rows differ"):
        fetch(reader, table, tmp)
    with conn.cursor() as cur:  # undo
        cur.execute(sql.SQL(
            "UPDATE _fd.{t} a SET _fairseal_row = b._fairseal_row FROM _fd.{t} b "
            "WHERE (a.rowid, b.rowid) IN ((1, 2), (2, 1))").format(t=sql.Identifier(table)))
    conn.commit()
    assert len(fetch(reader, table, tmp)) > 0

    # d. Server makes up its own secret values, encrypts them with its own key and
    #    locks that key for the reader: the owner's signature check refuses it.
    with conn.cursor() as cur:
        cur.execute(
            "SELECT d.storage_path, d.key_version, d.dataset_id FROM _fd.sensitive_datasets d "
            "JOIN _fd.metadata_tables m ON m.id = d.dataset_id WHERE m.table_name = %s",
            (table,))
        path, version, dataset_id = cur.fetchone()
        cur.execute("SELECT public_key FROM _fd.sensitive_user_keys WHERE user_id = %s",
                    (reader["id"],))
        reader_public = bytes(cur.fetchone()[0])
    conn.rollback()
    real_blob = storage.blobs[path]
    forger = crypto.generate_identity()
    fake_key = crypto.generate_dataset_key()
    with conn.cursor() as cur:
        cur.execute("SELECT valid_until FROM _fd.sensitive_datasets WHERE dataset_id = %s",
                    (dataset_id,))
        signed_until = cur.fetchone()[0].isoformat()
    conn.rollback()
    context = crypto.dataset_context(table, version, SENSITIVE, signed_until)
    storage.blobs[path] = crypto.encrypt_dataset(b"_fairseal_row,x\n", fake_key, forger, context)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE _fd.sensitive_key_wraps SET wrapped_key = %s "
            "WHERE dataset_id = %s AND recipient_id = %s",
            (crypto.seal_dataset_key(fake_key, reader_public), dataset_id, reader["id"]))
    conn.commit()
    with pytest.raises(FairsealError, match="not signed by the dataset owner"):
        fetch(reader, table, tmp)
    storage.blobs[path] = real_blob


def test_e2e_admin_dump_shows_no_secret_value(stack):
    """Plan step 8: everything an admin can read (every _fd table, the audit log,
    every stored file) is searched for the secret values in plain text."""
    conn, storage = stack["conn"], stack["storage"]
    owner = stack["person"]("curator", "owner")
    reader = stack["person"]("accessor", "reader")
    frame = synthetic_patients(seed=3)
    name = f"dump_{uuid.uuid4().hex[:8]}"
    table, tables = owner_upload(owner, frame, name)
    grant_normal_access(conn, owner, reader, tables)
    owner["ops"].grant(name, reader["email"], owner["pw"], assume_yes=True)
    owner["ops"].revoke(name, reader["email"], key_password=owner["pw"], rotate=True,
                        valid_until=days_from_now(60))

    secrets = sorted(set(frame["diagnosis"]) | set(frame["hiv_status"]))
    hits = {}
    with conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = '_fd'")
        for (tab,) in cur.fetchall():
            cur.execute(sql.SQL("SELECT row_to_json(t)::text FROM _fd.{} t").format(
                sql.Identifier(tab)))
            text = "\n".join(row[0] for row in cur.fetchall())
            for secret in secrets:
                if secret in text:
                    hits.setdefault(tab, []).append(secret)
    conn.rollback()
    for path, blob in storage.blobs.items():
        for secret in secrets:
            if secret.encode() in blob:
                hits.setdefault(path, []).append(secret)
    print(f"\nsearched {len(secrets)} secret values; places found: {hits or 'none'}")
    assert hits == {}


def test_e2e_wide_dataset_split_over_two_tables(stack):
    """Microbiome tables often have >1199 columns, which core splits into _p1, _p2.
    The owner's tool remembers both table names; a reader's tool gets them from
    the server, and a list with a table missing is refused."""
    conn, tmp = stack["conn"], stack["tmp"]
    owner = stack["person"]("curator", "owner")
    reader = stack["person"]("accessor", "reader")
    frame = synthetic_patients(n=120, seed=5, extra_taxa=1300)
    name = f"wide_{uuid.uuid4().hex[:8]}"
    table, tables = owner_upload(owner, frame, name, k=3, l=0.0, t=0.95)
    print(f"\nwide upload stored as {tables}")
    assert len(tables) == 2
    assert len(fetch(owner, name, tmp)) > 0  # owner has the local mapping
    grant_normal_access(conn, owner, reader, tables)
    owner["ops"].grant(name, reader["email"], owner["pw"], assume_yes=True)
    # The reader's tool has no record of this upload; the server lists both tables.
    got = fetch(reader, table, tmp)
    print(f"reader fetched {len(got)} rows x {len(got.columns)} columns "
          f"(original file has {len(frame.columns)} columns); "
          f"extra: {sorted(set(got.columns) - set(frame.columns))}, "
          f"missing: {sorted(set(frame.columns) - set(got.columns))}")
    assert set(got.columns) == set(frame.columns)

    # A server that leaves the second table out of its list is refused.
    real_get = reader["ops"].client.get_dataset
    reader["ops"].client.get_dataset = lambda t: {**real_get(t), "tables": tables[:1]}
    with pytest.raises(FairsealError, match="plain rows differ"):
        fetch(reader, table, tmp)


def test_e2e_server_replays_old_version(stack, monkeypatch):
    """The owner renews (version 2, later date); a hostile server puts version 1
    back, file, locked key and date included. A reader's computer that already saw
    version 2 refuses it at once; one that never did accepts it until version 1's
    own date, then refuses it. The genuine version 2 still opens."""
    conn, tmp, storage = stack["conn"], stack["tmp"], stack["storage"]
    owner = stack["person"]("curator", "owner")
    reader = stack["person"]("accessor", "reader")
    name = f"replay_{uuid.uuid4().hex[:8]}"
    table, tables = owner_upload(owner, synthetic_patients(seed=13), name)
    grant_normal_access(conn, owner, reader, tables)
    owner["ops"].grant(name, reader["email"], owner["pw"], assume_yes=True)

    def current():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT d.dataset_id, d.storage_path, d.key_version, d.valid_until, "
                "w.wrapped_key FROM _fd.sensitive_datasets d "
                "JOIN _fd.metadata_tables m ON m.id = d.dataset_id "
                "JOIN _fd.sensitive_key_wraps w ON w.dataset_id = d.dataset_id "
                "AND w.key_version = d.key_version "
                "WHERE m.table_name = %s AND w.recipient_id = %s", (table, reader["id"]))
            row = cur.fetchone()
        conn.rollback()
        return row

    def serve(version_row, blob):
        dataset_id, path, key_version, valid_until, wrap = version_row
        storage.blobs[path] = blob
        with conn.cursor() as cur:
            cur.execute("DELETE FROM _fd.sensitive_key_wraps WHERE dataset_id = %s "
                        "AND recipient_id = %s", (dataset_id, reader["id"]))
            cur.execute("UPDATE _fd.sensitive_datasets SET key_version = %s, "
                        "storage_path = %s, valid_until = %s WHERE dataset_id = %s",
                        (key_version, path, valid_until, dataset_id))
            cur.execute(
                "INSERT INTO _fd.sensitive_key_wraps (owner_id, dataset_id, key_version, "
                "recipient_id, grant_user_id, wrapped_key, wrapped_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (owner["id"], dataset_id, key_version, reader["id"], reader["id"],
                 wrap, owner["id"]))
        conn.commit()

    v1 = current()
    v1_blob = storage.blobs[v1[1]]
    owner["ops"].store.trust_key(reader["id"], reader_fp(conn, reader))
    printed = []
    owner["ops"].output_fn = printed.append
    owner["ops"].renew(name, owner["pw"], valid_until=days_from_now(120))
    note = next(line for line in printed if line.startswith("fairseal-note-v1:"))
    v2 = current()
    v2_blob = storage.blobs[v2[1]]
    print(f"\nversion 1 good until {v1[3]}, version 2 good until {v2[3]}")

    # Reader's computer has only seen version 1 so far.
    serve(v1, v1_blob)  # hostile server: back to version 1
    assert len(fetch(reader, table, tmp)) > 0  # accepted: reader never saw v2

    serve(v2, v2_blob)  # honest for one download: reader now sees version 2
    assert len(fetch(reader, table, tmp)) > 0
    serve(v1, v1_blob)  # back to version 1, still before its date
    with pytest.raises(FairsealError, match="already saw version 2"):
        fetch(reader, table, tmp)

    # The same reader on another computer, which never saw version 2 (simulated
    # by removing the seen-versions file): only version 1's own date protects it.
    reader["ops"].store.seen_versions_path.unlink()
    # With the owner's note recorded, that computer refuses version 1 at once.
    reader["ops"].accept_note(note)
    with pytest.raises(FairsealError, match="already saw version 2"):
        fetch(reader, table, tmp)
    # Without the note (it never arrived), only version 1's own date protects it.
    reader["ops"].store.seen_versions_path.unlink()
    assert len(fetch(reader, table, tmp)) > 0  # before v1's date: accepted
    move_clock(monkeypatch, 31)  # one day past v1's date, well within v2's
    with pytest.raises(FairsealError, match="expired on"):
        fetch(reader, table, tmp)
    serve(v2, v2_blob)  # honest server again
    assert len(fetch(reader, table, tmp)) > 0

"""Real-Postgres checks for the in-place generalization wizard.

Run with run_tempdb_tests.sh, which starts a throwaway in-memory Postgres; skipped
otherwise. Datasets are created through core's real upload route, so these tests see
exactly what users get.
"""
import asyncio
import time
from io import BytesIO

import pandas as pd
import psycopg2
import pytest
from flask import Flask, g, session
from psycopg2 import sql

from src.dashboard.routes import upload as upload_route
from src.data import stored_table
from src.data.form import DataGeneralizationHandler
from src.exceptions import GenericExceptionHandler


# --- helpers -------------------------------------------------------------

@pytest.fixture
def app(tmp_path):
    app = Flask(__name__)
    app.secret_key = "tempdb"
    app.config["UPLOAD_FOLDER"] = str(tmp_path)
    return app


def upload(app, conn, owner, name, frame):
    """Store a dataset through core's real upload route; returns table names."""
    content = frame.to_csv(index=False).encode()
    with app.test_request_context(
        "/dashboard/upload", method="POST",
        data={"file": (BytesIO(content), f"{name}.csv"), "description": "", "origin": ""},
        content_type="multipart/form-data",
    ):
        g.db, g.user, g.role = conn, owner, "curator"
        result = upload_route.__wrapped__()
    response, status = result if isinstance(result, tuple) else (result, 200)
    assert status == 200, response.get_json()
    # Every test uses a fresh owner, so its tables are exactly this upload's.
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM _fd.metadata_tables WHERE owner_id = %s "
            "AND main_table LIKE %s ORDER BY id",
            (owner, f"{name}%"),
        )
        tables = [row[0] for row in cur.fetchall()]
    conn.rollback()
    assert tables
    return tables


def raw_rows(conn, table):
    """Every stored value exactly, NULLs as None, ordered by row number."""
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL("SELECT * FROM _fd.{} ORDER BY rowid").format(sql.Identifier(table))
        )
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
    conn.rollback()
    return names, rows


class Wizard:
    """Drives the real wizard handlers, carrying the session between steps."""

    def __init__(self, app, conn, user, role):
        self.app, self.conn, self.user, self.role = app, conn, user, role
        self.state = {}

    def step(self, action, data=None):
        with self.app.test_request_context(
            "/data/data_generalization", method="POST", data=data or {}
        ):
            session.update(self.state)
            g.db, g.user, g.role = self.conn, self.user, self.role
            handler = DataGeneralizationHandler()
            try:
                result = action(handler)
                if asyncio.iscoroutine(result):
                    asyncio.run(result)
            finally:
                self.state = dict(session)
            return handler

    def open(self, table):
        return self.step(lambda h: h.handle_table_select(table))

    def drop(self, columns):
        return self.step(lambda h: h.handle_columns_drop(), {"columns_to_drop": columns})

    def missing(self, columns=()):
        return self.step(lambda h: h.handle_missing_values(), {"columns_to_drop": list(columns)})

    def quasi(self, columns):
        return self.step(lambda h: h.handle_quasi_identifiers(), {"quasi_identifiers": columns})

    def map(self, column, mapping):
        data = {f"mapping_{column}_{old}": new for old, new in mapping.items()}
        return self.step(lambda h: h.handle_mapping(), data)

    def save(self, confirm=True):
        return self.step(
            lambda h: h.handle_save_to_table(),
            {"confirm_replace": "yes"} if confirm else {},
        )

    def run_to_save(self, table, drop, column, mapping):
        self.open(table)
        self.drop(drop)
        self.missing()
        self.quasi([column])
        return self.map(column, mapping)


def sample():
    return pd.DataFrame({
        "patient": ["P1", "P2", "P3", "P4"],
        "Age2": ["23", "37", "41", "29"],
        "bmi": ["1.50", "", "22.0", "19.25"],
        "city": ["Leiden", "Delft", "Leiden", "Delft"],
        "name": ["Ann", "Bob", "Cy", "Di"],
    })


AGE_MAP = {"23": "20-29", "29": "20-29", "37": "30-39", "41": "40-49"}


# --- 1-2: reading and listing --------------------------------------------

def test_01_open_reads_values_exactly_as_stored(app, conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "exact", sample())[0]
    frame = stored_table.export_table(conn.cursor(), table)
    conn.rollback()
    assert list(frame["bmi"]) == ["1.50", "", "22.0", "19.25"]
    assert list(frame["rowid"]) == ["1", "2", "3", "4"]


def test_02_editable_tables_follow_ownership(app, conn, make_user):
    alice, bob, admin = make_user("curator"), make_user("curator"), make_user("admin")
    a = upload(app, conn, alice, "alice", sample())[0]
    b = upload(app, conn, bob, "bob", sample())[0]
    cur = conn.cursor()
    alice_sees = stored_table.editable_tables(cur, alice, "curator")
    admin_sees = stored_table.editable_tables(cur, admin, "admin")
    accessor_sees = stored_table.editable_tables(cur, make_user("accessor"), "accessor")
    conn.rollback()
    assert a in alice_sees and b not in alice_sees
    assert {a, b} <= set(admin_sees)
    assert accessor_sees == []
    assert not any(t in ("metadata_tables", "user_roles", "dataset_grants") for t in admin_sees)


# --- 3-4: the full wizard run --------------------------------------------

def test_03_full_wizard_run_changes_only_what_the_user_changed(app, conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "full", sample())[0]
    names_before, rows_before = raw_rows(conn, table)

    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    _, rows_mid = raw_rows(conn, table)
    assert rows_mid == rows_before, "the database changed before Save"
    handler = wizard.save()

    names_after, rows_after = raw_rows(conn, table)
    assert names_after == [n for n in names_before if n != "name"]
    before = [dict(zip(names_before, r)) for r in rows_before]
    after = [dict(zip(names_after, r)) for r in rows_after]
    for old, new in zip(before, after):
        for column in names_after:
            if column == "Age2":
                assert new[column] == AGE_MAP[old[column]]
            else:
                assert new[column] == old[column], (column, old[column], new[column])
    assert "4 values replaced, 1 columns removed" in handler.ctx["message"]


def test_04_saving_twice_changes_nothing(app, conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "twice", sample())[0]
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    wizard.save()
    after_first = raw_rows(conn, table)
    handler = wizard.save()
    assert raw_rows(conn, table) == after_first
    assert "0 values replaced, 0 columns removed" in handler.ctx["message"]


# --- 5-8: someone else, locking, all-or-nothing ---------------------------

def test_05_value_changed_meanwhile_refuses_and_writes_nothing(app, conn, other_conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "stale", sample())[0]
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    with other_conn.cursor() as cur:
        cur.execute(
            sql.SQL("UPDATE _fd.{} SET \"Age2\" = '99' WHERE rowid = 3").format(sql.Identifier(table))
        )
    other_conn.commit()
    before = raw_rows(conn, table)
    with pytest.raises(GenericExceptionHandler) as exc:
        wizard.save()
    assert exc.value.status_code == 409 and "Nothing was saved" in exc.value.message
    assert raw_rows(conn, table) == before
    assert "name" in before[0]


def test_06_column_added_meanwhile_refuses_and_writes_nothing(app, conn, other_conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "layout", sample())[0]
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    with other_conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE _fd.{} ADD COLUMN extra TEXT").format(sql.Identifier(table)))
    other_conn.commit()
    before = raw_rows(conn, table)
    with pytest.raises(GenericExceptionHandler) as exc:
        wizard.save()
    assert exc.value.status_code == 409
    assert raw_rows(conn, table) == before


def test_06b_row_added_meanwhile_refuses_and_writes_nothing(app, conn, other_conn, make_user):
    # The new row was never generalized, so saving would leave it identifying.
    owner = make_user("curator")
    table = upload(app, conn, owner, "rowadded", sample())[0]
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    with other_conn.cursor() as cur:
        cur.execute(
            sql.SQL("INSERT INTO _fd.{} (patient, \"Age2\") VALUES ('h5', '52')").format(
                sql.Identifier(table)
            )
        )
    other_conn.commit()
    before = raw_rows(conn, table)
    with pytest.raises(GenericExceptionHandler) as exc:
        wizard.save()
    assert exc.value.status_code == 409
    assert raw_rows(conn, table) == before


def test_06c_stored_empty_text_cell_can_be_changed(app, conn, make_user):
    # The copy shows NULL and '' both as an empty cell; a change to a stored ''
    # must save, not be mistaken for someone else's edit.
    owner = make_user("curator")
    table = upload(app, conn, owner, "emptytext", sample())[0]
    with conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE _fd.{} SET city = '' WHERE rowid = 2").format(sql.Identifier(table)))
    conn.commit()
    snapshot = stored_table.export_table(conn.cursor(), table)
    conn.rollback()
    path = f"{app.config['UPLOAD_FOLDER']}/emptytext.csv"
    snapshot.to_csv(path, index=False)
    snapshot = stored_table.read_text_csv(path)
    edited = snapshot.copy()
    edited["city"] = ["South", "South", "South", "South"]
    plan = stored_table.plan_changes(
        snapshot, edited, stored_table.protected_columns(snapshot.columns)
    )
    stored_table.apply_changes(
        conn.cursor(), table, snapshot.columns.tolist(), snapshot["rowid"].tolist(), plan
    )
    conn.commit()
    names, rows = raw_rows(conn, table)
    assert [dict(zip(names, r))["city"] for r in rows] == ["South"] * 4


def test_06d_stored_text_na_can_be_mapped_and_saved(app, conn, make_user):
    # pandas reads "NA" as missing by default; here it is a stored value to map.
    owner = make_user("curator")
    table = upload(app, conn, owner, "natext", sample())[0]
    # Set the text directly: the upload itself may read "NA" as missing.
    with conn.cursor() as cur:
        for row_id, text in ((1, "NA"), (2, "null"), (4, "None")):
            cur.execute(
                sql.SQL("UPDATE _fd.{} SET city = %s WHERE rowid = %s").format(sql.Identifier(table)),
                (text, row_id),
            )
    conn.commit()
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(
        table, [], "city", {"NA": "unknown", "null": "unknown", "None": "unknown", "Leiden": "South"}
    )
    wizard.save()
    names, rows = raw_rows(conn, table)
    assert [dict(zip(names, r))["city"] for r in rows] == ["unknown", "unknown", "South", "unknown"]


def test_06e_save_is_audited_without_the_replaced_values(app, conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "audit", sample())[0]
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    wizard.save()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT action, after_state FROM _fd.plugin_audit "
            "WHERE resource = 'dataset_generalization' AND actor = %s",
            (owner,),
        )
        rows = cur.fetchall()
    conn.rollback()
    assert len(rows) == 1
    action, after = rows[0]
    assert action == "replace_values"
    assert after["table"] == table and after["changed_cells"] == 4
    assert after["dropped_columns"] == ["name"]
    assert "Ann" not in str(after) and "37" not in str(after)


def test_07_save_in_progress_blocks_other_writers(app, conn, other_conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "lock", sample())[0]
    snapshot = stored_table.export_table(conn.cursor(), table)
    conn.rollback()
    edited = snapshot.copy()
    edited["Age2"] = edited["Age2"].map(AGE_MAP)
    plan = stored_table.plan_changes(
        snapshot, edited, stored_table.protected_columns(snapshot.columns)
    )
    stored_table.apply_changes(
        conn.cursor(), table, snapshot.columns.tolist(), snapshot["rowid"].tolist(), plan
    )
    # Save not committed yet: another writer must wait.
    with other_conn.cursor() as cur:
        cur.execute("SET lock_timeout = '300ms'")
        with pytest.raises(psycopg2.errors.LockNotAvailable):
            cur.execute(
                sql.SQL("UPDATE _fd.{} SET bmi = 'x' WHERE rowid = 1").format(sql.Identifier(table))
            )
    other_conn.rollback()
    conn.rollback()


def test_08_failure_in_second_column_undoes_the_first(app, conn, other_conn, make_user):
    owner = make_user("curator")
    table = upload(app, conn, owner, "atomic", sample())[0]
    snapshot = stored_table.export_table(conn.cursor(), table)
    conn.rollback()
    edited = snapshot.copy()
    edited["Age2"] = edited["Age2"].map(AGE_MAP)
    edited["city"] = ["South", "South", "South", "South"]
    plan = stored_table.plan_changes(
        snapshot, edited, stored_table.protected_columns(snapshot.columns)
    )
    assert list(plan["updates"]) == ["Age2", "city"]
    with other_conn.cursor() as cur:  # makes the city update stale
        cur.execute(sql.SQL("UPDATE _fd.{} SET city = 'Gouda' WHERE rowid = 2").format(sql.Identifier(table)))
    other_conn.commit()
    before = raw_rows(conn, table)
    with pytest.raises(stored_table.StaleTableError):
        stored_table.apply_changes(
            conn.cursor(), table, snapshot.columns.tolist(), snapshot["rowid"].tolist(), plan
        )
    conn.rollback()
    assert raw_rows(conn, table) == before


# --- 9-11 ------------------------------------------------------------------

def test_09_capitals_and_digits_in_column_names(app, conn, make_user):
    owner = make_user("curator")
    frame = pd.DataFrame({"patient": ["P1", "P2"], "BMI_2024": ["20", "30"], "Sex": ["F", "M"]})
    table = upload(app, conn, owner, "names", frame)[0]
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, [], "BMI_2024", {"20": "low", "30": "high"})
    wizard.save()
    names, rows = raw_rows(conn, table)
    assert "BMI_2024" in names
    assert [dict(zip(names, r))["BMI_2024"] for r in rows] == ["low", "high"]


def test_10_curator_cannot_open_or_save_someone_elses_table(app, conn, make_user):
    alice, mallory = make_user("curator"), make_user("curator")
    table = upload(app, conn, alice, "private", sample())[0]
    with pytest.raises(GenericExceptionHandler) as exc:
        Wizard(app, conn, mallory, "curator").open(table)
    assert exc.value.status_code == 404
    # Even with a run opened by the owner, another curator's save is refused.
    wizard = Wizard(app, conn, alice, "curator")
    wizard.run_to_save(table, ["name"], "Age2", AGE_MAP)
    before = raw_rows(conn, table)
    wizard.user = mallory
    with pytest.raises(GenericExceptionHandler) as exc:
        wizard.save()
    assert exc.value.status_code == 404
    assert raw_rows(conn, table) == before


def test_11_five_thousand_rows_save_quickly_and_completely(app, conn, make_user):
    owner = make_user("curator")
    n = 5000
    frame = pd.DataFrame({
        "patient": [f"P{i}" for i in range(n)],
        "age": [str(20 + i % 50) for i in range(n)],
        "other": [f"{i}.0" for i in range(n)],
    })
    table = upload(app, conn, owner, "big", frame)[0]
    mapping = {str(a): f"{a // 10 * 10}s" for a in range(20, 70)}
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(table, [], "age", mapping)
    started = time.perf_counter()
    handler = wizard.save()
    seconds = time.perf_counter() - started
    names, rows = raw_rows(conn, table)
    ages = [dict(zip(names, r))["age"] for r in rows]
    assert all(a.endswith("s") for a in ages)
    assert f"{n} values replaced" in handler.ctx["message"]
    print(f"\n5000-row save took {seconds:.2f} s")
    assert seconds < 30

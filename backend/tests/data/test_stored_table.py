"""The generalization wizard editing a stored table (src/data/stored_table.py).

Covers: what a save would change, that unchanged values are never rewritten,
that the wizard cannot remove rows or touch the row number / patient ID /
fairseal tag, that a concurrent change makes the save write nothing, and the
handler steps from choosing a table to saving.
"""
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from flask import Flask, g, session

from src.data import stored_table
from src.data.form import DataGeneralizationHandler
from src.exceptions import GenericExceptionHandler


COLUMNS = ["rowid", "patient", "_fairseal_row", "age", "bmi", "city"]


def _snapshot():
    return pd.DataFrame({
        "rowid": ["1", "2", "3"],
        "patient": ["h1", "h2", "h3"],
        "_fairseal_row": ["t1", "t2", "t3"],
        "age": ["23", "37", "41"],
        "bmi": ["1.50", None, "22.0"],
        "city": ["Leiden", "Delft", "Leiden"],
    })


PROTECTED = stored_table.protected_columns(COLUMNS)
ROW_IDS = ["1", "2", "3"]


def test_protected_columns_are_row_number_patient_and_tag():
    assert PROTECTED == ["rowid", "patient", "_fairseal_row"]


def test_unchanged_copy_changes_nothing_even_for_decimal_text():
    plan = stored_table.plan_changes(_snapshot(), _snapshot(), PROTECTED)
    assert plan == {"dropped": [], "updates": {}}


def test_mapping_and_drop_become_cell_updates_and_column_drop():
    edited = _snapshot().drop(columns=["city"])
    edited["age"] = ["20-29", "30-39", "40-49"]
    edited.loc[0, "bmi"] = "1.50"  # unchanged text stays unchanged
    plan = stored_table.plan_changes(_snapshot(), edited, PROTECTED)
    assert plan["dropped"] == ["city"]
    assert plan["updates"] == {
        "age": [("1", "23", "20-29"), ("2", "37", "30-39"), ("3", "41", "40-49")]
    }


def test_row_order_in_working_copy_does_not_matter():
    edited = _snapshot().iloc[::-1].reset_index(drop=True)
    assert stored_table.plan_changes(_snapshot(), edited, PROTECTED)["updates"] == {}


@pytest.mark.parametrize("edit, message", [
    (lambda f: f.drop(index=0), "rows were added or removed"),
    (lambda f: f.drop(columns=["patient"]), "protected column patient was removed"),
    (lambda f: f.drop(columns=["_fairseal_row"]), "protected column _fairseal_row"),
    (lambda f: f.assign(_fairseal_row=["t2", "t1", "t3"]), "protected column _fairseal_row was changed"),
    (lambda f: f.assign(extra=["x", "y", "z"]), "columns the stored table does not"),
])
def test_edits_the_wizard_cannot_make_are_refused(edit, message):
    with pytest.raises(ValueError, match=message):
        stored_table.plan_changes(_snapshot(), edit(_snapshot()), PROTECTED)


class _FakeCursor:
    """Records SQL; answers the column lookup; reports updated row counts."""

    def __init__(self, columns, updated_rows=None, row_ids=(1, 2, 3)):
        self.columns = columns
        self.row_ids = row_ids
        self.updated_rows = updated_rows
        self.statements = []
        self.rowcount = 0
        self.connection = MagicMock(encoding="UTF8")

    def mogrify(self, template, args):
        return repr(args).encode()

    def execute(self, query, params=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        self.statements.append(text)
        if "information_schema.columns" in text:
            self._rows = [(c,) for c in self.columns]
        if text.startswith("Composed([SQL('SELECT ')"):  # the stored row numbers
            self._rows = [(r,) for r in self.row_ids]
        if text.startswith("UPDATE"):
            self.rowcount = self.updated_rows if self.updated_rows is not None else text.count("(")

    def fetchall(self):
        return self._rows


def _plan():
    edited = _snapshot().drop(columns=["city"])
    edited["age"] = ["20-29", "30-39", "40-49"]
    return stored_table.plan_changes(_snapshot(), edited, PROTECTED)


def test_apply_locks_updates_only_unchanged_stored_values_then_drops():
    cur = _FakeCursor(COLUMNS, updated_rows=3)
    with patch.object(stored_table.sql.Composed, "as_string", lambda self, ctx: "UPDATE t SET age = v.new FROM (VALUES %s) WHERE t.age IS NOT DISTINCT FROM v.old"):
        summary = stored_table.apply_changes(cur, "example_p1", COLUMNS, ROW_IDS, _plan())
    assert any("LOCK TABLE" in str(s) for s in cur.statements)
    assert any("IS NOT DISTINCT FROM v.old" in s for s in cur.statements)
    assert any("DROP COLUMN" in str(s) for s in cur.statements)
    assert summary == {"changed_cells": 3, "changed_columns": ["age"], "dropped_columns": ["city"]}


def test_value_changed_by_someone_else_makes_save_stale():
    cur = _FakeCursor(COLUMNS, updated_rows=2)  # one stored value no longer matches
    with patch.object(stored_table.sql.Composed, "as_string", lambda self, ctx: "UPDATE t FROM (VALUES %s)"):
        with pytest.raises(stored_table.StaleTableError):
            stored_table.apply_changes(cur, "example_p1", COLUMNS, ROW_IDS, _plan())
    assert not any("DROP COLUMN" in str(s) for s in cur.statements)


def test_column_layout_changed_by_someone_else_makes_save_stale():
    cur = _FakeCursor(COLUMNS + ["new_column"])
    with pytest.raises(stored_table.StaleTableError):
        stored_table.apply_changes(cur, "example_p1", COLUMNS, ROW_IDS, _plan())
    assert not any(str(s).startswith("UPDATE") for s in cur.statements)


def test_row_added_by_someone_else_makes_save_stale():
    # A row stored after the wizard copied the table was never generalized.
    cur = _FakeCursor(COLUMNS, row_ids=(1, 2, 3, 4))
    with pytest.raises(stored_table.StaleTableError, match="rows were added"):
        stored_table.apply_changes(cur, "example_p1", COLUMNS, ROW_IDS, _plan())
    assert not any(str(s).startswith("UPDATE") for s in cur.statements)


def test_row_removed_by_someone_else_makes_save_stale():
    cur = _FakeCursor(COLUMNS, row_ids=(1, 3))
    with pytest.raises(stored_table.StaleTableError, match="removed"):
        stored_table.apply_changes(cur, "example_p1", COLUMNS, ROW_IDS, _plan())


def test_update_accepts_empty_text_where_the_copy_has_an_empty_cell():
    # The working file cannot tell NULL from empty text; both must match.
    cur = _FakeCursor(COLUMNS, updated_rows=3)
    seen = []
    with patch.object(stored_table.sql.Composed, "as_string", lambda self, ctx: seen.append(repr(self)) or "UPDATE t (VALUES %s)"):
        stored_table.apply_changes(cur, "example_p1", COLUMNS, ROW_IDS, _plan())
    assert any("OR (v.old IS NULL AND t." in q and "= ''))" in q for q in seen)


def test_text_like_na_is_read_as_text_not_as_missing(tmp_path):
    path = tmp_path / "copy.csv"
    path.write_text("rowid,city\n1,NA\n2,null\n3,\n")
    frame = stored_table.read_text_csv(path)
    assert frame["city"].tolist()[:2] == ["NA", "null"]
    assert pd.isna(frame.loc[2, "city"])


# --- handler steps -------------------------------------------------------

@pytest.fixture
def app(tmp_path):
    app = Flask(__name__)
    app.secret_key = "test"
    app.config["UPLOAD_FOLDER"] = str(tmp_path)
    return app


def _db():
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = MagicMock()
    return conn


def _open_table(handler):
    with (
        patch("src.data.form.assert_can_modify_table"),
        patch.object(stored_table, "editable_tables", return_value=["example_p1"]),
        patch.object(stored_table, "export_table", return_value=_snapshot()),
    ):
        handler.handle_table_select("example_p1")


def test_opening_a_table_makes_text_copies_and_touches_nothing(app):
    with app.test_request_context("/data/data_generalization", method="POST"):
        g.db, g.user, g.role = _db(), "owner", "curator"
        handler = DataGeneralizationHandler()
        _open_table(handler)
        assert session["source_table"] == "example_p1"
        assert session["protected_columns"] == ["rowid", "patient", "_fairseal_row"]
        working = pd.read_csv(session["uploaded_filepath"], dtype=str)
        assert working.loc[0, "bmi"] == "1.50"
        assert "stays unchanged" in handler.ctx["message"]
        g.db.commit.assert_not_called()


def test_wizard_refuses_dropping_patient_column_of_a_stored_table(app):
    import asyncio
    with app.test_request_context(
        "/data/data_generalization", method="POST", data={"columns_to_drop": ["patient"]}
    ):
        g.db, g.user, g.role = _db(), "owner", "curator"
        handler = DataGeneralizationHandler()
        _open_table(handler)
        with pytest.raises(GenericExceptionHandler) as exc:
            asyncio.run(DataGeneralizationHandler().handle_columns_drop())
        assert "'patient' cannot be dropped" in exc.value.message


def _edit_working_copy():
    working = pd.read_csv(session["uploaded_filepath"], dtype=str)
    working["age"] = ["20-29", "30-39", "40-49"]
    working.drop(columns=["city"]).to_csv(session["uploaded_filepath"], index=False)
    session["all_steps_completed"] = True


def test_save_needs_finished_steps_and_confirmation(app):
    with app.test_request_context("/data/data_generalization", method="POST", data={}):
        g.db, g.user, g.role = _db(), "owner", "curator"
        _open_table(DataGeneralizationHandler())
        with pytest.raises(GenericExceptionHandler) as exc:
            DataGeneralizationHandler().handle_save_to_table()
        assert "Finish all" in exc.value.message
        session["all_steps_completed"] = True
        with pytest.raises(GenericExceptionHandler) as exc:
            DataGeneralizationHandler().handle_save_to_table()
        assert "Tick the box" in exc.value.message
        g.db.commit.assert_not_called()


def test_save_writes_changes_commits_and_reminds_fairseal_owner(app):
    with app.test_request_context(
        "/data/data_generalization", method="POST", data={"confirm_replace": "yes"}
    ):
        g.db, g.user, g.role = _db(), "owner", "curator"
        _open_table(DataGeneralizationHandler())
        _edit_working_copy()
        summary = {"changed_cells": 3, "changed_columns": ["age"], "dropped_columns": ["city"]}
        with (
            patch("src.data.form.assert_can_modify_table"),
            patch.object(stored_table, "apply_changes", return_value=summary) as apply,
            patch("src.data.form.audit_record") as audit,
        ):
            handler = DataGeneralizationHandler()
            handler.handle_save_to_table()
        assert apply.call_args.args[3] == ["1", "2", "3"]
        plan = apply.call_args.args[4]
        # Audited with names and counts only, never the replaced values.
        audit.assert_called_once_with(
            "dataset_generalization", "owner", "replace_values",
            after={"table": "example_p1", **summary},
        )
        assert "23" not in repr(audit.call_args)
        assert plan["dropped"] == ["city"]
        assert [cell[2] for cell in plan["updates"]["age"]] == ["20-29", "30-39", "40-49"]
        g.db.commit.assert_called_once()
        assert session["saved_to_table"] is True
        assert "3 values replaced, 1 columns removed" in handler.ctx["message"]
        assert "fairseal prune" in handler.ctx["message"]


def test_stale_save_rolls_back_and_says_nothing_was_saved(app):
    with app.test_request_context(
        "/data/data_generalization", method="POST", data={"confirm_replace": "yes"}
    ):
        g.db, g.user, g.role = _db(), "owner", "curator"
        _open_table(DataGeneralizationHandler())
        _edit_working_copy()
        with (
            patch("src.data.form.assert_can_modify_table"),
            patch.object(stored_table, "apply_changes", side_effect=stored_table.StaleTableError("x")),
        ):
            with pytest.raises(GenericExceptionHandler) as exc:
                DataGeneralizationHandler().handle_save_to_table()
            assert "Nothing was saved" in exc.value.message
        assert exc.value.status_code == 409
        g.db.rollback.assert_called()
        g.db.commit.assert_not_called()


def test_file_run_cannot_save_to_database(app):
    with app.test_request_context(
        "/data/data_generalization", method="POST", data={"confirm_replace": "yes"}
    ):
        g.db, g.user, g.role = _db(), "owner", "curator"
        session["all_steps_completed"] = True
        with pytest.raises(GenericExceptionHandler) as exc:
            DataGeneralizationHandler().handle_save_to_table()
        assert "uploaded file" in exc.value.message


# --- what the user reads --------------------------------------------------

def _render(template, **ctx):
    import os
    from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
    from src.data.routes import routes as data_routes

    root = os.path.join(os.path.dirname(__file__), "..", "..", "..", "frontend", "templates")
    app = Flask(__name__)
    app.secret_key = "test"
    app.jinja_loader = ChoiceLoader([
        # The real layout needs the whole app; only the page body matters here.
        DictLoader({"dashboard/layout.html": "{% block content %}{% endblock %}"}),
        FileSystemLoader(root),
    ])
    app.register_blueprint(data_routes, url_prefix="/data")
    app.jinja_env.globals["csrf_input"] = lambda: ""
    with app.test_request_context("/data/data_generalization"):
        from flask import render_template
        return " ".join(render_template(template, **ctx).split())


BASE = {"protected_columns": ["rowid", "patient", "_fairseal_row"], "column_names": COLUMNS}


def test_start_page_offers_stored_dataset_and_says_file_is_not_stored():
    html = _render("data/data_generalization.html", uploaded=False,
                   editable_tables=["example_p1"], protected_columns=[])
    assert "Generalize a stored dataset" in html
    assert '<option value="example_p1">' in html
    assert "Generalize a file before storing it" in html
    assert "Nothing is stored in the database" in html


def test_working_on_table_says_stored_data_unchanged_and_hides_system_columns():
    html = _render("data/data_generalization.html", uploaded=True,
                   source_table="example_p1", **BASE)
    assert "stored data is <strong>not changed</strong> until you click" in html
    assert 'value="age"' in html
    for hidden in ("rowid", "patient", "_fairseal_row"):
        assert f'value="{hidden}"' not in html


def test_final_step_asks_to_save_with_confirmation_and_fairseal_note():
    html = _render("data/data_generalization.html", uploaded=True, columns_dropped=True,
                   missing_values_reviewed=True, quasi_identifiers_selected=True,
                   all_steps_completed=True, source_table="example_p1",
                   has_fairseal_tag=True, **BASE)
    assert "is <strong>still unchanged</strong>" in html
    assert 'name="confirm_replace" value="yes" required' in html
    assert 'value="save_to_table"' in html
    assert "fairseal prune" in html
    assert "has been generalised" not in html


def test_after_save_page_says_stored_dataset_changed():
    html = _render("data/data_generalization.html", uploaded=True, columns_dropped=True,
                   missing_values_reviewed=True, quasi_identifiers_selected=True,
                   all_steps_completed=True, source_table="example_p1",
                   saved_to_table=True, **BASE)
    assert "now holds the generalized version" in html
    assert 'value="save_to_table"' not in html


def test_file_run_final_step_says_nothing_stored_and_offers_download():
    html = _render("data/data_generalization.html", uploaded=True, columns_dropped=True,
                   missing_values_reviewed=True, quasi_identifiers_selected=True,
                   all_steps_completed=True, protected_columns=["_fairseal_row"],
                   column_names=["age"])
    assert "Nothing has been stored in the database." in html
    assert "/data/download_generalized" in html
    assert 'value="save_to_table"' not in html

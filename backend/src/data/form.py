"""
Handlers for data generalization and P29 score calculation.
"""

import os
import uuid

from flask import request, session, current_app, g
from psycopg2 import Error as DatabaseError
from werkzeug.utils import secure_filename

import logging

from src.exceptions import GenericExceptionHandler
from AnonyBiome.anonymization.p_29 import P_29_score
from .helpers import (
    allowed_file,
    calculate_missing_percentages,
    map_values_and_output_percentages,
    identify_quasi_identifiers_with_distinct_values,
    drop_columns,
)
from src.form_handler import BaseHandler
from kernel.audit import record as audit_record
from src.dashboard.helpers import assert_can_modify_table
from . import stored_table

_log = logging.getLogger(__name__)

# Session keys for a wizard run on a stored table (see stored_table.py).
TABLE_SESSION_KEYS = ("source_table", "source_snapshot", "protected_columns", "saved_to_table")


def protected_columns():
    """Columns the wizard must not drop, map or score in the current run."""
    return session.get("protected_columns") or [stored_table.FAIRSEAL_ROW]


def _label(column):
    if column == stored_table.FAIRSEAL_ROW:
        return "The fairseal row tag"
    return f"Column '{column}'"


def refuse_protected(columns, action):
    blocked = [c for c in columns if c in protected_columns()]
    if blocked:
        raise GenericExceptionHandler(
            f"{_label(blocked[0])} cannot be {action}: the stored dataset needs it "
            "to keep rows linked.",
            status_code=400,
        )


class DataGeneralizationHandler(BaseHandler):
    """
    Manage dataset upload, column dropping, missing values handling, quasi-identifier selection, and mapping for anonymization.

    ---
    tags:
    - data-generalization
    summary: Perform dataset preparation and generalization steps for anonymization.
    """

    def __init__(self):
        super().__init__()
        self._ctx.update(
            {
                "uploaded": session.get("uploaded", False),
                "columns_dropped": session.get("columns_dropped", False),
                "missing_values_reviewed": session.get(
                    "missing_values_reviewed", False
                ),
                "quasi_identifiers_selected": session.get(
                    "quasi_identifiers_selected", False
                ),
                "all_steps_completed": session.get("all_steps_completed", False),
                "column_names": session.get("column_names", []),
                "columns_to_drop": session.get("columns_to_drop", []),
                "quasi_identifiers": session.get("quasi_identifiers", []),
                "quasi_identifier_values": session.get("quasi_identifier_values", {}),
                "distinct_values": session.get("distinct_values", {}),
                "current_quasi_identifier": session.get(
                    "current_quasi_identifier", None
                ),
                "mappings": session.get("mappings", {}),
                "missing_percentages": session.get("missing_percentages", {}),
                "updated_percentages": session.get("updated_percentages", {}),
                "source_table": session.get("source_table"),
                "protected_columns": protected_columns(),
                "saved_to_table": session.get("saved_to_table", False),
                "has_fairseal_tag": stored_table.FAIRSEAL_ROW
                in session.get("column_names", []),
                "message": None,
            }
        )

    def _validate_file(self, file):
        """
        Validate the uploaded file.

        ---
        tags:
        - data-generalization
        summary: Ensure file is present and has an allowed extension.
        responses:
            400:
                description: Invalid or missing file
        """
        if not file or not hasattr(file, "filename") or not allowed_file(file.filename):
            raise GenericExceptionHandler("Invalid or missing file.")
        return True

    async def handle_file_upload(self, file):
        """
        Handle the file upload and load dataset.

        ---
        tags:
        - data-generalization
        summary: Save uploaded file, load dataframe, and update session state.
        responses:
            200:
                description: File imported successfully
            400:
                description: File upload failed
        """
        self._validate_file(file)
        # A file run never writes to the database.
        for key in TABLE_SESSION_KEYS:
            session.pop(key, None)
        # Unique per upload: the upload folder is shared by all users, so a
        # plain filename would let two curators overwrite each other's
        # in-progress file (and /download_generalized would then serve it).
        filename = f"{uuid.uuid4().hex}_{secure_filename(file.filename)}"
        self._filepath = os.path.join(
            current_app.config["UPLOAD_FOLDER"], filename)

        try:
            file.save(self._filepath)
            df = self._load_dataframe()
            updates = {
                "uploaded": True,
                "column_names": df.columns.tolist(),
                "uploaded_filepath": self._filepath,
                "message": "File imported successfully.",
            }
            self._update_session_and_context(updates)
        except Exception as e:
            raise GenericExceptionHandler(
                f"File upload failed: {str(e)}", status_code=400
            )

    def _new_upload_path(self, label):
        filename = f"{uuid.uuid4().hex}_{secure_filename(label)}.csv"
        return os.path.join(current_app.config["UPLOAD_FOLDER"], filename)

    def handle_table_select(self, table_name):
        """Start the wizard on a copy of a stored table the user may change.

        The database is not touched until handle_save_to_table.
        """
        if not table_name:
            raise GenericExceptionHandler("Choose a stored dataset.", status_code=400)
        with g.db.cursor() as cur:
            try:
                assert_can_modify_table(cur, table_name, g.user, g.role)
            except PermissionError:
                raise GenericExceptionHandler("Dataset not found.", status_code=404)
            if table_name not in stored_table.editable_tables(cur, g.user, g.role):
                raise GenericExceptionHandler("Dataset not found.", status_code=404)
            try:
                frame = stored_table.export_table(cur, table_name)
                # Read-only: end the transaction now, so opening a table in the
                # wizard never holds a lock on it.
                g.db.rollback()
            except (DatabaseError, ValueError):
                g.db.rollback()
                _log.exception("wizard: exporting stored table failed")
                raise GenericExceptionHandler(
                    "Could not read the stored dataset.", status_code=500
                )
        if frame.empty:
            raise GenericExceptionHandler("The stored dataset has no rows.", status_code=400)
        working = self._new_upload_path(table_name)
        snapshot = self._new_upload_path(table_name + "_snapshot")
        frame.to_csv(working, index=False)
        frame.to_csv(snapshot, index=False)
        for key in TABLE_SESSION_KEYS:
            session.pop(key, None)
        self._filepath = working
        self._update_session_and_context({
            "uploaded": True,
            "uploaded_filepath": working,
            "source_table": table_name,
            "source_snapshot": snapshot,
            "protected_columns": stored_table.protected_columns(frame.columns),
            "saved_to_table": False,
            "column_names": frame.columns.tolist(),
            "has_fairseal_tag": stored_table.FAIRSEAL_ROW in frame.columns,
            "message": (
                f"Opened a working copy of stored dataset '{table_name}'. The stored "
                "data stays unchanged until you click 'Save to stored dataset' at the end."
            ),
        })
        self._update_context({"protected_columns": protected_columns()})

    def handle_save_to_table(self):
        """Write the wizard's changes back to the stored table, in one transaction."""
        table_name = session.get("source_table")
        snapshot_path = session.get("source_snapshot")
        if not table_name or not snapshot_path:
            raise GenericExceptionHandler(
                "This run is on an uploaded file, not a stored dataset.", status_code=400
            )
        if not session.get("all_steps_completed"):
            raise GenericExceptionHandler(
                "Finish all generalization steps before saving.", status_code=400
            )
        if request.form.get("confirm_replace") != "yes":
            raise GenericExceptionHandler(
                "Tick the box to confirm the original values will be replaced.",
                status_code=400,
            )
        edited = self._load_dataframe()
        snapshot = stored_table.read_text_csv(snapshot_path)
        try:
            plan = stored_table.plan_changes(
                snapshot, edited, stored_table.protected_columns(snapshot.columns)
            )
        except ValueError as exc:
            raise GenericExceptionHandler(
                f"Cannot save: {exc}.", status_code=400
            )
        conn = g.db
        try:
            with conn.cursor() as cur:
                try:
                    assert_can_modify_table(cur, table_name, g.user, g.role)
                except PermissionError:
                    raise GenericExceptionHandler("Dataset not found.", status_code=404)
                summary = stored_table.apply_changes(
                    cur, table_name, snapshot.columns.tolist(),
                    snapshot[stored_table.ROW_ID].tolist(), plan,
                )
            # The originals are gone after this save, so record who replaced
            # what, in the same transaction. Only names and counts: the old
            # values are exactly what generalization is meant to remove.
            audit_record(
                "dataset_generalization", g.user, "replace_values",
                after={"table": table_name, **summary},
            )
            conn.commit()
        except stored_table.StaleTableError:
            conn.rollback()
            raise GenericExceptionHandler(
                "The stored dataset was changed by someone else after you opened it "
                "in the wizard. Nothing was saved; start again from the stored dataset.",
                status_code=409,
            )
        except GenericExceptionHandler:
            conn.rollback()
            raise
        except DatabaseError:
            conn.rollback()
            _log.exception("wizard: saving to stored table failed")
            raise GenericExceptionHandler(
                "Saving to the stored dataset failed. Nothing was saved.", status_code=500
            )
        _log.info(
            "wizard saved to stored table %s by %s: %s", table_name, g.user, summary
        )
        # The saved state is the new baseline, so saving twice changes nothing.
        edited.to_csv(snapshot_path, index=False)
        message = (
            f"Saved to stored dataset '{table_name}': {summary['changed_cells']} values "
            f"replaced, {len(summary['dropped_columns'])} columns removed. The original "
            "values are no longer stored."
        )
        if stored_table.FAIRSEAL_ROW in snapshot.columns:
            message += (
                " This dataset has encrypted sensitive columns: its owner must run "
                "'fairseal prune' before researchers can fetch it again."
            )
        self._update_session_and_context({"saved_to_table": True, "message": message})
        self._ctx["save_summary"] = summary

    async def handle_columns_drop(self):
        """
        Drop selected columns from the dataset.

        ---
        tags:
        - data-generalization
        summary: Remove columns specified by the user and update session state.
        """
        df = self._load_dataframe()
        columns_to_drop = request.form.getlist("columns_to_drop")
        refuse_protected(columns_to_drop, "dropped")

        if not columns_to_drop:
            updates = {
                "columns_dropped": True,
                "column_names": df.columns.tolist(),
                "missing_percentages": calculate_missing_percentages(df),
                "message": "No direct identifiers dropped. Proceeding to next step.",
            }
            self._update_session_and_context(updates)
            return

        if drop_columns(df, columns_to_drop):
            self._save_dataframe(df)
            updates = {
                "columns_dropped": True,
                "column_names": df.columns.tolist(),
                "missing_percentages": calculate_missing_percentages(df),
                "message": "Direct identifiers dropped successfully.",
            }
            self._update_session_and_context(updates)

    async def handle_missing_values(self):
        """
        Handle columns with missing values by dropping them.

        ---
        tags:
        - data-generalization
        summary: Drop columns with missing values as specified by the user.
        """
        df = self._load_dataframe()
        columns_to_drop = request.form.getlist("columns_to_drop")
        refuse_protected(columns_to_drop, "dropped")

        if not columns_to_drop:
            updates = {
                "missing_values_reviewed": True,
                "column_names": df.columns.tolist(),
                "message": "No missing value columns dropped. Proceeding to next step.",
            }
            self._update_session_and_context(updates)
            return

        if drop_columns(df, columns_to_drop):
            self._save_dataframe(df)
            updates = {
                "missing_values_reviewed": True,
                "column_names": df.columns.tolist(),
                "message": "Columns with missing values dropped successfully.",
            }
            self._update_session_and_context(updates)

    async def handle_quasi_identifiers(self):
        """
        Process selected quasi-identifiers and prepare for mapping.

        ---
        tags:
        - data-generalization
        summary: Identify quasi-identifiers and collect distinct values for mapping.
        """
        df = self._load_dataframe()
        quasi_identifiers = request.form.getlist("quasi_identifiers")
        refuse_protected(quasi_identifiers, "a quasi-identifier")
        self._update_session_and_context(
            {"quasi_identifiers": quasi_identifiers})

        if not quasi_identifiers:
            updates = {
                "quasi_identifiers_selected": True,
                "all_steps_completed": True,
                "message": "No quasi-identifiers selected. Dataset has been generalized.",
            }
            self._update_session_and_context(updates)
        else:
            distinct_vals, qi_values = identify_quasi_identifiers_with_distinct_values(
                df, quasi_identifiers
            )
            updates = {
                "quasi_identifiers_selected": True,
                "distinct_values": distinct_vals,
                "quasi_identifier_values": qi_values,
                "current_quasi_identifier": quasi_identifiers[0],
                "current_quasi_identifier_index": 0,
                "message": "Quasi-identifiers selected",
            }
            self._update_session_and_context(updates)

    async def handle_mapping(self):
        """
        Map quasi-identifier values to generalized values.

        ---
        tags:
        - data-generalization
        summary: Update dataset with mapped values for quasi-identifiers and
                 progress through mapping steps.
        responses:
            400:
                description: No current quasi-identifier set
        """
        df = self._load_dataframe()
        mappings = session.get("mappings", {})
        current_qi = session.get("current_quasi_identifier")

        if not current_qi:
            raise GenericExceptionHandler(
                "No current quasi-identifier set.", status_code=400
            )

        if current_qi not in mappings:
            mappings[current_qi] = {}

        prefix = f"mapping_{current_qi}_"
        for key in request.form:
            if key.startswith(prefix):
                val = key[len(prefix):]
                mappings[current_qi][val] = request.form[key]

        df, updated = map_values_and_output_percentages(
            df, [current_qi], mappings)
        self._save_dataframe(df)

        updates = {
            "mappings": mappings,
            "quasi_identifier_values": {
                **session.get("quasi_identifier_values", {}),
                current_qi: updated[current_qi],
            },
            "updated_percentages": updated,
            "message": f"Values for '{current_qi}' mapped successfully.",
        }
        self._update_session_and_context(updates)

        qi_index = session.get("current_quasi_identifier_index", 0)
        if qi_index + 1 < len(session["quasi_identifiers"]):
            next_qi = session["quasi_identifiers"][qi_index + 1]
            self._update_session_and_context(
                {
                    "current_quasi_identifier_index": qi_index + 1,
                    "current_quasi_identifier": next_qi,
                }
            )
        else:
            self._update_session_and_context(
                {
                    "current_quasi_identifier": None,
                    "all_steps_completed": True,
                    "message": "All quasi-identifier values mapped successfully.",
                }
            )


class DataP29ScoreHandler(BaseHandler):
    """
    Handle calculation of the P29 privacy score for anonymized datasets.

    ---
    tags:
    - scoring
    summary: Calculate P29 score based on quasi-identifiers and sensitive attributes.
    """

    def __init__(self):
        super().__init__()
        self._ctx.update(
            {
                "uploaded": session.get("uploaded", False),
                "columns": [],
                "quasi_identifiers": session.get("quasi_identifiers", []),
                "sensitive_attributes": session.get("sensitive_attributes", []),
                "source_table": session.get("source_table"),
                "protected_columns": protected_columns(),
                "saved_to_table": session.get("saved_to_table", False),
                "error": None,
                "message": None,
            }
        )

    def prepare_form(self):
        """
        Prepare form with dataset columns.

        ---
        tags:
        - scoring
        summary: Load dataset columns for user selection.
        """
        self.df = self._load_dataframe()
        self._ctx["columns"] = self.df.columns.tolist()

    def handle_score_calculation(self):
        """
        Calculate the P29 score from selected quasi-identifiers and sensitive attributes.

        ---
        tags:
        - scoring
        summary: Validate inputs and calculate P29 score.
        responses:
            400:
                description: Validation errors such as overlapping columns or missing selections
            200:
                description: P29 score calculated successfully
        """
        quasi_idents = request.form.getlist("quasi_identifiers")
        sens_attr = request.form.getlist("sensitive_attributes")
        blocked = [c for c in quasi_idents + sens_attr if c in protected_columns()]
        if blocked:
            self._ctx["error"] = (
                f"{_label(blocked[0])} cannot be selected for privacy scoring."
            )
            return

        self._update_session_and_context(
            {
                "quasi_identifiers": quasi_idents,
                "sensitive_attributes": sens_attr,
            }
        )

        if set(quasi_idents) & set(sens_attr):
            self._ctx["error"] = (
                "A column cannot be both a quasi-identifier and a sensitive attribute."
            )
            return

        if not quasi_idents or not sens_attr:
            self._ctx["error"] = (
                "Please select both quasi-identifiers and sensitive attributes."
            )
            return

        try:
            res = P_29_score(self.df, quasi_idents, sens_attr)
        except Exception as exc:
            self._ctx["error"] = f"Score calculation failed: {exc}"
            return

        p29, problems, reasons, k_anon, min_l, max_t, _ = res

        # Guard against NaN/Inf from degenerate data before passing to template.
        import math

        def _safe_round(val, digits=1):
            try:
                f = float(val)
                if not math.isfinite(f):
                    return 0.0
                result = round(f, digits)
                # Normalize -0.0 → 0.0 so the template never renders "-0.0"
                return result if result != 0.0 else 0.0
            except (TypeError, ValueError):
                return 0.0

        # SVG gauge circumference for r=65 half-circle display (matches template placeholder)
        _FULL_DASH = 408.69

        def _dash(val):
            """Map a [0, 1] score to a stroke-dasharray length."""
            clamped = max(0.0, min(1.0, float(val) if math.isfinite(float(val)) else 0.0))
            return round(clamped * _FULL_DASH, 2)

        p29result = _safe_round(p29)
        minlresult = _safe_round(min_l)
        maxtresult = _safe_round(max_t)

        self._ctx.update(
            {
                "result": res,
                "p29result": p29result,
                "minlresult": minlresult,
                "maxtresult": maxtresult,
                "dashArrayp29": _dash(p29),
                "dashArrayminl": _dash(min_l),
                "dashArraymaxt": _dash(max_t),
                "k_anonresult": int(k_anon) if k_anon == k_anon else 0,
                "reason_result": list(reasons),
                "problems_result": [
                    f"{row}: {msg}" for row, msg in list(problems)[:10]
                ],
                "message": "p29 score calculated successfully.",
            }
        )

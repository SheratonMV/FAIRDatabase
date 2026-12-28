"""
Handlers for privacy processing and differential privacy noise addition in data anonymization workflows.
"""

import math

from flask import request, session
from src.form_handler import BaseHandler
from AnonyBiome.anonymization.p_29 import P_29_score
from .helpers import add_noise_to_df, validate_column_selection
from .thresholds import apply_thresholds, parse_thresholds, preview_counts
from src.exceptions import GenericExceptionHandler

import logging
_log = logging.getLogger(__name__)


class PrivacyProcessingHandler(BaseHandler):
    """
    Let the user choose k, l and t, preview how many rows they remove, then apply.

    GET shows the form; POST "Preview" only counts; POST "Apply" removes the
    failing groups, saves the working copy and scores what is left.
    """

    def __init__(self):
        super().__init__()
        self._filepath = session.get("uploaded_filepath")
        self._update_context(
            {
                "user_email": session.get("email"),
                "filepath": self._filepath,
                "current_path": request.path,
                "quasi_identifiers": session.get("quasi_identifiers", []),
                "sensitive_attributes": session.get("sensitive_attributes", []),
                # Refill the form with what the user typed, or chose last time.
                "k_value": session.get("k_threshold", ""),
                "l_value": session.get("l_threshold", ""),
                "t_value": session.get("t_threshold", ""),
                "preview": None,
                "applied": False,
                "error": None,
            }
        )

    def _columns_chosen(self):
        if self._ctx["quasi_identifiers"] and self._ctx["sensitive_attributes"]:
            return True
        self._ctx["error"] = (
            "Choose quasi-identifiers and sensitive attributes on the P29-Score page first."
        )
        return False

    def _read_thresholds(self):
        """Parse the form; on a bad value show the reason and return None."""
        self._update_context({
            "k_value": request.form.get("k", ""),
            "l_value": request.form.get("l", ""),
            "t_value": request.form.get("t", ""),
        })
        try:
            return parse_thresholds(request.form)
        except ValueError as exc:
            self._ctx["error"] = str(exc)
            return None

    def handle_preview(self):
        """Count the rows k alone and all three rules would remove; save nothing."""
        if not self._columns_chosen():
            return
        thresholds = self._read_thresholds()
        if thresholds is None:
            return
        df = self._load_dataframe()
        self._ctx["preview"] = self._counts(df, thresholds)

    def handle_apply(self):
        """Remove the failing groups, save the working copy, score what is left."""
        if not self._columns_chosen():
            return
        thresholds = self._read_thresholds()
        if thresholds is None:
            return
        k, l, t = thresholds
        quasi_idents = self._ctx["quasi_identifiers"]
        sens_attr = self._ctx["sensitive_attributes"]
        try:
            df = self._load_dataframe()
            filtered_df = apply_thresholds(df, quasi_idents, sens_attr, k, l, t)
            if filtered_df.empty:
                # Refuse rather than save an empty working copy.
                self._ctx["preview"] = self._counts(df, thresholds)
                self._ctx["error"] = "These settings remove every row; choose looser ones."
                return
            self._save_dataframe(filtered_df)
            self._update_session(
                {"k_threshold": k, "l_threshold": l, "t_threshold": t}
            )
            self._ctx["preview"] = {
                "total": len(df),
                "kept_by_k": None,
                "kept_all": len(filtered_df),
            }
            # Score the rows that are kept, not the input.
            self._evaluate_and_update_context(filtered_df, quasi_idents, sens_attr)
            self._ctx["applied"] = True
        except GenericExceptionHandler:
            raise
        except Exception:
            _log.exception("privacy filtering failed")
            raise GenericExceptionHandler(
                "Failed to apply the privacy thresholds.", status_code=500
            )

    def _counts(self, df, thresholds):
        k, l, t = thresholds
        return preview_counts(
            df, self._ctx["quasi_identifiers"], self._ctx["sensitive_attributes"], k, l, t
        )

    def _evaluate_and_update_context(self, df, quasi_idents, sens_attr):
        """Score the kept rows with P29 and put the numbers on the page."""
        p29, problems, reasons, k_anon, min_l, max_t, _ = P_29_score(
            df, quasi_idents, sens_attr
        )

        def _safe(val):
            try:
                f = float(val)
            except (TypeError, ValueError):
                return 0.0
            return round(f, 3) if math.isfinite(f) else 0.0

        # Length of the half-circle gauge in the template (r = 65).
        full_dash = 408.69

        def _dash(val):
            return round(max(0.0, min(1.0, _safe(val))) * full_dash, 2)

        self._update_context(
            {
                "p29result": _safe(p29),
                "minlresult": _safe(min_l),
                "maxtresult": _safe(max_t),
                "dashArrayp29": _dash(p29),
                "dashArrayminl": _dash(min_l),
                "dashArraymaxt": _dash(max_t),
                "k_anonresult": int(k_anon) if k_anon == k_anon else 0,
                "reason_result": list(reasons)[:10],
                "problems_result": [f"{row}: {msg}" for row, msg in list(problems)[:10]],
            }
        )


class DifferentialPrivacyHandler(BaseHandler):
    """
    Manage differential privacy noise addition to dataset columns.
    """

    def __init__(self):
        """
        Initialize handler and update context with path and column selections.
        ---
        tags:
          - differential-privacy
        responses:
          200:
            description: Context initialized.
        """
        super().__init__()
        self._update_context(
            {
                "current_path": request.path,
                "columns": False,
                "selected_columns": False,
            }
        )

    def prepare_columns(self):
        """Load dataframe and populate columns for the form."""
        import pandas as pd
        df = self._load_dataframe()
        quasi_idents, sensitive_attr = self._get_quasi_and_sensitive()
        other_columns = self._get_other_columns(df, quasi_idents, sensitive_attr)
        numeric_cols = df[other_columns].select_dtypes(include="number").columns.tolist()
        categorical_cols = [c for c in other_columns if c not in numeric_cols]
        self._ctx["columns"] = other_columns
        self._ctx["default_numerical"] = numeric_cols
        self._ctx["default_categorical"] = categorical_cols

    def handle_add_noise(self):
        """
        Add noise for differential privacy to selected columns.
        ---
        tags:
          - differential-privacy
        responses:
          200:
            description: Noise added and dataframe saved.
          400:
            description: Invalid column selection.
          500:
            description: Error during noise addition.
        """
        try:
            df = self._load_dataframe()
            quasi_idents, sensitive_attr = self._get_quasi_and_sensitive()
            other_columns = self._get_other_columns(df, quasi_idents, sensitive_attr)
            self._ctx.update({"columns": other_columns})

            categorical, numerical = self._get_selected_columns()

            print(f"DEBUG DP: other_columns={other_columns}")
            print(f"DEBUG DP: categorical={categorical}")
            print(f"DEBUG DP: numerical={numerical}")
            print(f"DEBUG DP: validation={self._validate_column_selection(other_columns, categorical, numerical)}")

            if not self._validate_column_selection(
                other_columns, categorical, numerical
            ):
                self._ctx["error"] = (
                    "Please select all columns. You cannot select a column in both lists."
                )
                return

            self._update_selected_columns(categorical, numerical)
            df_noisy = self._add_noise(df, categorical, numerical, epsilon=2.0)
            self._save_dataframe(df_noisy)

            self._update_context({"selected_columns": True})

        except GenericExceptionHandler:
            raise
        except Exception:
            _log.exception("noise addition failed")
            raise GenericExceptionHandler(
                "Noise addition failed.", status_code=500
            )

    def _get_quasi_and_sensitive(self):
        """
        Retrieve quasi-identifiers and sensitive attributes from session.
        ---
        tags:
          - differential-privacy
        responses:
          200:
            description: Returns tuple (quasi_identifiers, sensitive_attributes).
        """
        return (
            session.get("quasi_identifiers", []),
            session.get("sensitive_attributes", []),
        )

    def _get_other_columns(self, df, quasi_idents, sensitive_attr):
        """
        Get columns excluding quasi-identifiers and sensitive attributes.
        ---
        tags:
          - differential-privacy
        parameters:
          - name: df
            in: body
            type: object
            required: true
            description: Input dataframe.
          - name: quasi_idents
            in: body
            type: array
            items:
              type: string
            required: true
            description: Quasi-identifiers.
          - name: sensitive_attr
            in: body
            type: array
            items:
              type: string
            required: true
            description: Sensitive attributes.
        responses:
          200:
            description: List of column names not in quasi-identifiers or sensitive attributes.
        """
        all_columns = df.columns.tolist()
        return [col for col in all_columns if col not in quasi_idents + sensitive_attr]

    def _get_selected_columns(self):
        """
        Get selected categorical and numerical columns from form request.
        ---
        tags:
          - differential-privacy
        responses:
          200:
            description: Tuple (categorical_columns, numerical_columns) selected by user.
        """
        return (
            request.form.getlist("categorical_columns"),
            request.form.getlist("numerical_columns"),
        )

    def _validate_column_selection(self, valid_columns, categorical, numerical):
        """
        Validate selected columns are subsets of valid columns and disjoint.
        ---
        tags:
          - differential-privacy
        parameters:
          - name: valid_columns
            in: body
            type: array
            items:
              type: string
            required: true
            description: Valid columns for selection.
          - name: categorical
            in: body
            type: array
            items:
              type: string
            required: true
            description: Selected categorical columns.
          - name: numerical
            in: body
            type: array
            items:
              type: string
            required: true
            description: Selected numerical columns.
        responses:
          200:
            description: True if selection is valid, else False.
        """
        return validate_column_selection(valid_columns, categorical, numerical)

    def _update_selected_columns(self, categorical, numerical):
        """
        Save selected categorical and numerical columns to session.
        ---
        tags:
          - differential-privacy
        parameters:
          - name: categorical
            in: body
            type: array
            items:
              type: string
            required: true
            description: Selected categorical columns.
          - name: numerical
            in: body
            type: array
            items:
              type: string
            required: true
            description: Selected numerical columns.
        responses:
          200:
            description: Session updated with selected columns.
        """
        self._update_session(
            {
                "categorical_columns": categorical,
                "numerical_columns": numerical,
            }
        )

    def _add_noise(self, df, categorical, numerical, epsilon):
        """
        Add differential privacy noise to specified columns in dataframe.
        ---
        tags:
          - differential-privacy
        parameters:
          - name: df
            in: body
            type: object
            required: true
            description: Input dataframe.
          - name: categorical
            in: body
            type: array
            items:
              type: string
            required: true
            description: Categorical columns to add noise to.
          - name: numerical
            in: body
            type: array
            items:
              type: string
            required: true
            description: Numerical columns to add noise to.
          - name: epsilon
            in: body
            type: number
            required: true
            description: Privacy budget parameter.
        responses:
          200:
            description: Dataframe with noise added.
        """
        return add_noise_to_df(df, categorical, numerical, epsilon)

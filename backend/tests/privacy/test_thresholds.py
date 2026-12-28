"""The wizard's k, l, t settings: k means "at least k rows", as in fairseal."""

import pandas as pd
import pytest

from src.privacy.thresholds import apply_thresholds, parse_thresholds, preview_counts


def _frame():
    # Age groups of 5, 4 and 1 rows; diagnosis mixed inside each so l and t
    # are not what removes rows here.
    ages = [30] * 5 + [40] * 4 + [50]
    diag = ["a", "b", "a", "b", "a", "a", "b", "a", "b", "a"]
    return pd.DataFrame({"age": ages, "diagnosis": diag})


def test_group_of_exactly_k_rows_is_kept():
    kept = apply_thresholds(_frame(), ["age"], ["diagnosis"], k=5, l=0.0, t=0.99)
    assert sorted(kept["age"].unique()) == [30]
    assert len(kept) == 5


def test_k_matches_fairseal():
    from plugins.sensitive.fairseal.dataset import apply_privacy

    frame = _frame()
    for k in (2, 4, 5, 6):
        ours = apply_thresholds(frame, ["age"], ["diagnosis"], k=k, l=0.0, t=0.99)
        theirs = apply_privacy(frame, ["age"], ["diagnosis"], 0.99, k, 0.0)
        assert len(ours) == len(theirs), k


def test_preview_counts_rows_removed_by_each_rule():
    counts = preview_counts(_frame(), ["age"], ["diagnosis"], k=4, l=0.0, t=0.99)
    assert counts == {"total": 10, "kept_by_k": 9, "kept_all": 9}


@pytest.mark.parametrize("form, reason", [
    ({"k": "", "l": "0", "t": "0.5"}, "all three"),
    ({"k": "1", "l": "0", "t": "0.5"}, "at least 2"),
    ({"k": "2.5", "l": "0", "t": "0.5"}, "whole number"),
    ({"k": "5", "l": "1", "t": "0.5"}, "l must be"),
    ({"k": "5", "l": "0", "t": "1"}, "t must be"),
    ({"k": "5", "l": "x", "t": "0.5"}, "l must be a number"),
    ({"k": "5", "l": "nan", "t": "0.5"}, "l must be a number"),
])
def test_bad_settings_are_refused(form, reason):
    with pytest.raises(ValueError, match=reason):
        parse_thresholds(form)


def test_good_settings_are_parsed():
    assert parse_thresholds({"k": " 5 ", "l": "0.2", "t": "0.4"}) == (5, 0.2, 0.4)


# --- the privacy-processing page handler ------------------------------------

from flask import Flask  # noqa: E402

from src.privacy.form import PrivacyProcessingHandler  # noqa: E402


@pytest.fixture
def app_and_file(tmp_path):
    path = tmp_path / "working.csv"
    _frame().to_csv(path, index=False)
    app = Flask(__name__)
    app.secret_key = "test"
    return app, path


def _run(app, path, form, action):
    with app.test_request_context("/privacy/privacy_processing", method="POST",
                                  data={**form, "action": action}):
        from flask import session
        session.update({"uploaded_filepath": str(path),
                        "quasi_identifiers": ["age"],
                        "sensitive_attributes": ["diagnosis"]})
        handler = PrivacyProcessingHandler()
        getattr(handler, f"handle_{action}")()
        return handler.ctx, dict(session)


def test_preview_changes_nothing(app_and_file):
    app, path = app_and_file
    ctx, sess = _run(app, path, {"k": "5", "l": "0", "t": "0.99"}, "preview")
    assert ctx["error"] is None
    assert ctx["preview"] == {"total": 10, "kept_by_k": 5, "kept_all": 5}
    assert len(pd.read_csv(path)) == 10
    assert "k_threshold" not in sess


def test_apply_keeps_groups_of_k_and_scores_kept_rows(app_and_file):
    app, path = app_and_file
    ctx, sess = _run(app, path, {"k": "5", "l": "0", "t": "0.99"}, "apply")
    assert ctx["applied"] is True
    assert len(pd.read_csv(path)) == 5
    assert ctx["k_anonresult"] == 5  # scored after filtering, not before
    assert (sess["k_threshold"], sess["l_threshold"], sess["t_threshold"]) == (5, 0.0, 0.99)


def test_apply_refuses_to_remove_every_row(app_and_file):
    app, path = app_and_file
    ctx, _ = _run(app, path, {"k": "6", "l": "0", "t": "0.99"}, "apply")
    assert "every row" in ctx["error"]
    assert ctx["applied"] is False
    assert len(pd.read_csv(path)) == 10


def test_apply_with_bad_k_shows_reason(app_and_file):
    app, path = app_and_file
    ctx, _ = _run(app, path, {"k": "1", "l": "0", "t": "0.5"}, "apply")
    assert "at least 2" in ctx["error"]
    assert len(pd.read_csv(path)) == 10

import asyncio
from unittest.mock import MagicMock

import pandas as pd
import pytest
from flask import Flask

from src.data.form import DataGeneralizationHandler, DataP29ScoreHandler
from src.exceptions import GenericExceptionHandler


def _handler():
    handler = DataGeneralizationHandler.__new__(DataGeneralizationHandler)
    handler._load_dataframe = MagicMock(
        return_value=pd.DataFrame({"_fairseal_row": [1], "age": [20]})
    )
    handler._save_dataframe = MagicMock()
    handler._update_session_and_context = MagicMock()
    return handler


def test_fairseal_row_cannot_be_dropped_from_direct_identifiers():
    app = Flask(__name__)
    with app.test_request_context(
        "/data/data_generalization",
        method="POST",
        data={"columns_to_drop": ["_fairseal_row"]},
    ):
        with pytest.raises(GenericExceptionHandler):
            asyncio.run(_handler().handle_columns_drop())


def test_fairseal_row_cannot_be_dropped_during_missing_value_review():
    app = Flask(__name__)
    with app.test_request_context(
        "/data/data_generalization",
        method="POST",
        data={"columns_to_drop": ["_fairseal_row"]},
    ):
        with pytest.raises(GenericExceptionHandler):
            asyncio.run(_handler().handle_missing_values())


def test_fairseal_row_cannot_be_a_quasi_identifier():
    app = Flask(__name__)
    with app.test_request_context(
        "/data/data_generalization",
        method="POST",
        data={"quasi_identifiers": ["_fairseal_row"]},
    ):
        with pytest.raises(GenericExceptionHandler):
            asyncio.run(_handler().handle_quasi_identifiers())


def test_fairseal_row_cannot_be_used_for_p29_scoring():
    app = Flask(__name__)
    handler = DataP29ScoreHandler.__new__(DataP29ScoreHandler)
    handler._ctx = {"error": None}
    handler.df = pd.DataFrame({"_fairseal_row": [1], "age": [20]})
    with app.test_request_context(
        "/data/p29score",
        method="POST",
        data={"quasi_identifiers": ["_fairseal_row"], "sensitive_attributes": ["age"]},
    ):
        handler.handle_score_calculation()
    assert "fairseal row tag" in handler._ctx["error"]

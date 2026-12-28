"""fairseal signs the plain part in the form core stores it, worked out on the
uploader's computer (plugins/sensitive/fairseal/dataset.py `to_core_form`). If
core's upload ever changes how it stores names or patient IDs, every honest
fetch would be refused; this test runs core's real upload code to catch that."""
import csv
import io
from io import BytesIO
from unittest.mock import MagicMock, patch

import pandas as pd
from flask import Flask, g

from plugins.sensitive.fairseal.dataset import csv_bytes, split_dataset, to_core_form
from src.dashboard.routes import upload as upload_route


def test_core_stores_plain_part_exactly_as_fairseal_predicts():
    frame = pd.DataFrame({
        "patient id": ["p-1", "p,2"],
        "Age (yrs)": [20, 31],
        "BMI-kg/m2": ["21.5", ""],
        "diagnosis": ["a", "b"],
    })
    plain, _ = split_dataset(frame, ["diagnosis"])
    content = csv_bytes(plain)
    lines = list(csv.reader(io.StringIO(content.decode("utf-8"))))

    created = {}

    def create_table(cur, schema, table, columns, patient_col):
        created["columns"] = columns
        created["patient"] = patient_col

    app = Flask(__name__)
    app.config["UPLOAD_FOLDER"] = "/tmp"
    connection = MagicMock()
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    connection.cursor.return_value = cursor
    with app.test_request_context(
        "/dashboard/upload", method="POST",
        data={"file": (BytesIO(content), "data.csv")},
        content_type="multipart/form-data",
    ):
        g.db = connection
        g.user = "owner"
        with (
            patch("src.dashboard.routes.file_save_and_read", return_value=(lines, "data.csv")),
            patch("src.dashboard.routes.pg_ensure_schema_and_metadata"),
            patch("src.dashboard.routes.pg_create_data_table", side_effect=create_table),
            patch("src.dashboard.routes.pg_insert_metadata", return_value=1),
            patch("src.dashboard.routes.os.remove"),
        ):
            _, status = upload_route.__wrapped__()
    assert status == 200

    from src.dashboard.helpers import _clean_identifier
    names = [_clean_identifier(created["patient"])] + [
        _clean_identifier(c) for c in created["columns"]
    ]
    stored_rows = [call.args[1] for call in cursor.execute.call_args_list]
    stored = pd.DataFrame(stored_rows, columns=names)

    predicted = to_core_form(plain)
    assert sorted(stored.columns) == sorted(predicted.columns)
    stored = stored[predicted.columns].sort_values("_fairseal_row").reset_index(drop=True)
    predicted = predicted.sort_values("_fairseal_row").reset_index(drop=True)
    pd.testing.assert_frame_equal(stored, predicted)

from io import BytesIO
from unittest.mock import MagicMock, patch

from flask import Flask, g

from src.dashboard.helpers import pg_insert_data_rows, pg_insert_metadata
from src.dashboard.routes import _upload_chunks, dataset_csv, upload as upload_route


class _Cursor:
    def __init__(self):
        self.description = None
        self._one = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        text = str(query)
        if "metadata_tables" in text:
            self._one = (1,)
        else:
            self.description = [("patient_id",), ("_fairseal_row",), ("age",)]
            self._rows = [("hashed-patient", "row-1", "20")]

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows


class _Connection:
    def cursor(self):
        return _Cursor()

    def rollback(self):
        pass


def test_insert_metadata_returns_dataset_id():
    cursor = MagicMock()
    cursor.fetchone.return_value = (42,)
    assert pg_insert_metadata(cursor, "fd", "table", "main", "", "", "owner") == 42
    assert "RETURNING id" in str(cursor.execute.call_args.args[0])


def test_raw_csv_preserves_all_columns_and_row_tag():
    app = Flask(__name__)
    with app.test_request_context("/dashboard/datasets/example/csv"):
        g.db = _Connection()
        g.user = "owner"
        g.role = "curator"
        with patch("src.dashboard.routes.assert_can_read_table"):
            response = dataset_csv.__wrapped__("example")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "patient_id" in body
    assert "_fairseal_row" in body


def test_upload_response_contains_table_names_and_ids():
    app = Flask(__name__)
    app.config["UPLOAD_FOLDER"] = "/tmp"
    connection = MagicMock()
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    connection.cursor.return_value = cursor
    with app.test_request_context(
        "/dashboard/upload",
        method="POST",
        data={"file": (BytesIO(b"patient,age\\np1,20\\n"), "data.csv")},
        content_type="multipart/form-data",
    ):
        g.db = connection
        g.user = "owner"
        with (
            patch("src.dashboard.routes.file_save_and_read", return_value=(
                [["_fairseal_row", "patient", "age"], ["row-1", "p1", "20"]], "data.csv"
            )),
            patch("src.dashboard.routes.pg_ensure_schema_and_metadata"),
            patch("src.dashboard.routes.pg_create_data_table") as create_table,
            patch("src.dashboard.routes.pg_insert_metadata", return_value=42),
            patch("src.dashboard.routes.pg_insert_data_rows") as insert_rows,
            patch("src.dashboard.routes.os.remove"),
        ):
            response, status = upload_route.__wrapped__()
    payload = response.get_json()
    assert status == 200
    assert payload["tables"] == ["data_p1"]
    assert payload["dataset_ids"] == [42]
    assert payload["table_details"] == [{"id": 42, "table_name": "data_p1"}]
    assert create_table.call_args.args[3] == ["_fairseal_row", "age"]
    assert create_table.call_args.args[4] == "patient"
    assert insert_rows.call_args.args[3] == "patient"
    assert insert_rows.call_args.args[4] == [["p1", "row-1", "20"]]


def test_fairseal_tag_is_replicated_into_every_upload_chunk():
    columns = [f"column_{index}" for index in range(1201)] + ["_fairseal_row"]
    chunks = _upload_chunks(columns)
    assert len(chunks) == 2
    assert all(chunk[0] == "_fairseal_row" for chunk in chunks)
    assert all(len(chunk) <= 1200 for chunk in chunks)
    assert {column for chunk in chunks for column in chunk if column != "_fairseal_row"} == set(columns[:-1])


def test_chunk_insert_maps_values_by_source_column_name():
    cursor = MagicMock()
    rows = [["patient", "tag-1", "a", "b"], ["patient-2", "tag-2", "c", "d"]]
    pg_insert_data_rows(
        cursor, "fd", "table", "patient", rows,
        ["_fairseal_row", "column_2"], 0,
        source_columns=["_fairseal_row", "column_1", "column_2"],
    )
    assert cursor.execute.call_count == 2
    assert cursor.execute.call_args_list[0].args[1][1:] == ["tag-1", "b"]
    assert cursor.execute.call_args_list[1].args[1][1:] == ["tag-2", "d"]

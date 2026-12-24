import io

import pandas as pd
import pytest

from app import get_db


def _download(client):
    """The wizard's working copy, as the download button gives it."""
    response = client.get("/data/download_generalized")
    assert response.status_code == 200
    return pd.read_csv(io.BytesIO(response.data), dtype=str)


class TestDataGeneralization:
    @pytest.fixture(autouse=True)
    def setup(self, app, logged_in_user, tmp_path):
        """
        Log in a test user who may use the wizard.

        A new account gets the read-only "visualizer" role, and the wizard is
        for curators and admins, so every page would answer 403. Give the
        account the curator role; the role is read on every request.

        Uploads go to a fresh temporary folder: the shared app fixture names
        tests/uploads, which does not exist in the repo.
        """
        self.client, self.user = logged_in_user
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        with app.app_context():
            conn = get_db()
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO _fd.user_roles (user_id, role) VALUES (%s, 'curator') "
                    "ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role",
                    (self.user.id,),
                )
            conn.commit()

    def upload_file(self, load_test_file):
        """
        Return form data for uploading a CSV file using test fixture.
        """
        csv_content = load_test_file("df.csv", mode="rb")
        return {
            "file": (io.BytesIO(csv_content), "df.csv"),
            "submit_button": "upload_file",
        }

    def test_upload_file(self, load_test_file):
        """
        Test uploading a CSV file.
        """
        response = self.client.post(
            "/data/data_generalization",
            content_type="multipart/form-data",
            data=self.upload_file(load_test_file),
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"File imported successfully." in response.data

    def test_submit_columns_to_drop(self, load_test_file):
        """
        Test dropping direct identifier columns.
        """
        self.test_upload_file(load_test_file)

        response = self.client.post(
            "/data/data_generalization",
            data={"submit_button": "submit_columns", "columns_to_drop": ["race"]},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"Direct identifiers dropped successfully." in response.data
        assert "race" not in _download(self.client).columns

    def test_submit_missing_values(self, load_test_file):
        """
        Test dropping columns with missing values.
        """
        self.test_upload_file(load_test_file)

        response = self.client.post(
            "/data/data_generalization",
            data={
                "submit_button": "submit_missing_values",
                "columns_to_drop": ["max_glu_serum"],
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"Columns with missing values dropped successfully." in response.data
        assert "max_glu_serum" not in _download(self.client).columns

    def test_submit_quasi_identifiers(self, load_test_file):
        """
        Test selecting quasi-identifiers.
        """
        self.test_upload_file(load_test_file)

        response = self.client.post(
            "/data/data_generalization",
            data={
                "submit_button": "submit_quasi_identifiers",
                "quasi_identifiers": ["age", "gender", "race"],
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"Quasi-identifiers selected" in response.data

    def test_submit_mapping(self, load_test_file):
        """
        Test value mapping for quasi-identifiers.

        The first quasi-identifier is age; its form fields are named
        mapping_<column>_<value>, one per value shown on the page.
        """
        self.test_submit_quasi_identifiers(load_test_file)

        response = self.client.post(
            "/data/data_generalization",
            data={
                "submit_button": "submit_mapping",
                "mapping_age_[20-30)": "20-39",
                "mapping_age_[30-40)": "20-39",
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        # The page escapes the quotes around the column name.
        assert b"Values for &#39;age&#39; mapped successfully." in response.data
        ages = set(_download(self.client)["age"])
        assert "20-39" in ages
        assert not {"[20-30)", "[30-40)"} & ages
        assert "[40-50)" in ages  # values without a mapping stay as they were

    def test_session_persistence(self, load_test_file):
        """
        Test session persistence across GET requests.
        """
        self.test_upload_file(load_test_file)

        response = self.client.get("/data/data_generalization")
        assert response.status_code == 200
        assert b"Editing an uploaded file." in response.data

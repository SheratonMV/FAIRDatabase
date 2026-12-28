"""Real-Postgres checks for fairseal pairing and the sensitive plugin's schema.

Run with run_tempdb_tests.sh, which starts a throwaway in-memory Postgres; skipped
otherwise. Datasets are created through core's real upload route and read back
through core's real CSV export, so these tests see exactly what users get.
"""
import os

import pandas as pd
import pytest
from flask import g
from psycopg2 import sql

from plugins.sensitive.fairseal.dataset import (
    check_plain_rows,
    read_csv,
    seal_plain_rows,
    split_dataset,
    to_core_form,
)
from plugins.sensitive.fairseal.errors import FairsealError
from src.dashboard.routes import dataset_csv


from tests.realdb.test_wizard_realdb import (  # noqa: E402
    AGE_MAP, Wizard, app, sample, upload,
)


def export(app, conn, user, role, table):
    """Read a stored table through core's real CSV export."""
    with app.test_request_context(f"/dashboard/datasets/{table}/raw"):
        g.db, g.user, g.role = conn, user, role
        response = dataset_csv.__wrapped__(table)
    return read_csv(response.get_data(), allow_row_tag=True)


# --- 12-14: fairseal pairing on real data ----------------------------------

def _fairseal_upload(app, conn, owner, name, frame, sensitive):
    plain, sensitive_part = split_dataset(frame, sensitive)
    tables = upload(app, conn, owner, name, plain)
    return plain, sensitive_part, tables


def _merged_export(app, conn, owner, tables):
    """Core export of every chunk, merged on the row tag like the tool does."""
    from plugins.sensitive.fairseal.client import FairsealClient

    client = FairsealClient.__new__(FairsealClient)
    client._download_core_raw = lambda t: export(app, conn, owner, "curator", t)
    return client.download_core_tables(tables)


def test_12_stored_plain_part_is_exactly_what_fairseal_predicts(app, conn, make_user):
    owner = make_user("curator")
    frame = sample().assign(diagnosis=["a", "b", "a", "c"])
    plain, sensitive, tables = _fairseal_upload(app, conn, owner, "seal", frame, ["diagnosis"])
    assert len(tables) == 1
    stored = _merged_export(app, conn, owner, tables)
    predicted = to_core_form(plain)
    assert sorted(set(stored.columns) - {"rowid"}) == sorted(predicted.columns)
    sealed = seal_plain_rows(sensitive, predicted)
    check_plain_rows(stored, sealed)  # raises if any row differs


def test_13_wide_dataset_split_into_two_tables_still_matches(app, conn, make_user):
    owner = make_user("curator")
    n_rows, n_cols = 3, 1300
    data = {"patient": [f"P{i}" for i in range(n_rows)]}
    for c in range(n_cols):
        data[f"c{c}"] = [str(c * 10 + r) for r in range(n_rows)]
    data["diagnosis"] = ["a", "b", "c"]
    plain, sensitive, tables = _fairseal_upload(
        app, conn, owner, "wide", pd.DataFrame(data), ["diagnosis"]
    )
    assert len(tables) == 2
    stored = _merged_export(app, conn, owner, tables)
    check_plain_rows(stored, seal_plain_rows(sensitive, to_core_form(plain)))


def test_14_wizard_save_breaks_pairing_until_owner_re_signs(app, conn, make_user):
    owner = make_user("curator")
    frame = sample().assign(diagnosis=["a", "b", "a", "c"])
    plain, sensitive, tables = _fairseal_upload(app, conn, owner, "reseal", frame, ["diagnosis"])
    sealed = seal_plain_rows(sensitive, to_core_form(plain))
    wizard = Wizard(app, conn, owner, "curator")
    wizard.run_to_save(tables[0], ["name"], "Age2", AGE_MAP)
    handler = wizard.save()
    assert "fairseal prune" in handler.ctx["message"]
    stored = _merged_export(app, conn, owner, tables)
    with pytest.raises(FairsealError, match="4 of 4 plain rows differ"):
        check_plain_rows(stored, sealed)
    # What prune does: the owner re-signs the pairing with the reviewed plain part.
    check_plain_rows(stored, seal_plain_rows(sensitive, stored))
    assert set(stored["_fairseal_row"]) == set(plain["_fairseal_row"])


# --- 15-17: sensitive plugin schema -----------------------------------------

SCHEMA_SQL = os.path.join(
    os.path.dirname(__file__), "..", "..", "sql", "001_schema.sql"
)


def test_15_sensitive_schema_applies_again_without_error(conn):
    with open(SCHEMA_SQL) as handle:
        schema = handle.read()
    for _ in range(2):  # the loader applies it at every boot
        with conn.cursor() as cur:
            cur.execute(schema)
        conn.commit()


def _sensitive_dataset(app, conn, owner, grantee):
    table = upload(app, conn, owner, "wraps", sample())[0]
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM _fd.metadata_tables WHERE table_name = %s", (table,))
        dataset_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO _fd.dataset_grants (dataset_id, user_id, granted_by) VALUES (%s, %s, %s)",
            (dataset_id, grantee, owner),
        )
        cur.execute(
            "INSERT INTO _fd.sensitive_datasets (owner_id, dataset_id, column_names, storage_path, key_version) "
            "VALUES (%s, %s, ARRAY['diagnosis'], 'sensitive-blobs/x.bin', 1)",
            (owner, dataset_id),
        )
        for recipient, grant_user in ((owner, None), (grantee, grantee)):
            cur.execute(
                "INSERT INTO _fd.sensitive_key_wraps (owner_id, dataset_id, key_version, recipient_id, "
                "grant_user_id, wrapped_key, wrapped_by) VALUES (%s, %s, 1, %s, %s, 'k', %s)",
                (owner, dataset_id, recipient, grant_user, owner),
            )
    conn.commit()
    return dataset_id


def _wrap_recipients(conn, dataset_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT recipient_id::text FROM _fd.sensitive_key_wraps WHERE dataset_id = %s",
            (dataset_id,),
        )
        result = sorted(r[0] for r in cur.fetchall())
    conn.rollback()
    return result


def test_16_removing_normal_access_removes_the_locked_key(app, conn, make_user):
    owner, grantee = make_user("curator"), make_user("accessor")
    dataset_id = _sensitive_dataset(app, conn, owner, grantee)
    assert _wrap_recipients(conn, dataset_id) == sorted([owner, grantee])
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM _fd.dataset_grants WHERE dataset_id = %s AND user_id = %s",
            (dataset_id, grantee),
        )
    conn.commit()
    assert _wrap_recipients(conn, dataset_id) == [owner]


def test_17_deleting_the_dataset_removes_sensitive_records(app, conn, make_user):
    owner, grantee = make_user("curator"), make_user("accessor")
    dataset_id = _sensitive_dataset(app, conn, owner, grantee)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM _fd.metadata_tables WHERE id = %s", (dataset_id,))
        cur.execute("SELECT count(*) FROM _fd.sensitive_datasets WHERE dataset_id = %s", (dataset_id,))
        assert cur.fetchone()[0] == 0
    conn.commit()
    assert _wrap_recipients(conn, dataset_id) == []

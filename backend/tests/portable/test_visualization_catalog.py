"""The Visualization page's dataset list shows uploaded datasets only.

The ``_fd`` schema also holds the app's bookkeeping (user_roles, dataset_grants,
audit logs, key wraps). Those tables once appeared in the catalog, with their
row counts, to every logged-in role. Here we upload one small dataset through
the same helpers the Upload page uses and check the list holds that dataset
and nothing else.
"""
from src.dashboard.helpers import (
    pg_create_data_table,
    pg_ensure_schema_and_metadata,
    pg_insert_data_rows,
    pg_insert_metadata,
)
from src.visualization.helpers import get_available_datasets


def test_catalog_lists_only_uploaded_datasets(db_conn):
    columns = ["age", "Bacteroides"]
    rows = [["S1", "40", "12.5"], ["S2", "61", "30.1"], ["S3", "35", "8.0"]]
    with db_conn.cursor() as cur:
        pg_ensure_schema_and_metadata(cur, "fd")
        pg_create_data_table(cur, "fd", "cohort_p1", columns, "sample_id")
        pg_insert_metadata(cur, "fd", "cohort_p1", "cohort", "demo", "test")
        pg_insert_data_rows(cur, "fd", "cohort_p1", "sample_id", rows, columns, 0)

    tables = get_available_datasets(db_conn)

    assert [t["name"] for t in tables] == ["cohort_p1"]
    assert tables[0]["rows"] == 3


def test_catalog_empty_before_first_upload(db_conn):
    with db_conn.cursor() as cur:
        cur.execute("SELECT to_regclass('_fd.metadata_tables')")
        if cur.fetchone()[0] is not None:
            cur.execute("DROP TABLE _fd.metadata_tables CASCADE")

    assert get_available_datasets(db_conn) == []


def test_admin_search_list_skips_bookkeeping_tables(db_conn):
    """The Search, Display and Update pages list tables through these filters;
    for an admin they used to pass every _fd table through, bookkeeping included."""
    from src.dashboard.helpers import filter_owned_tables, filter_readable_tables

    with db_conn.cursor() as cur:
        pg_ensure_schema_and_metadata(cur, "fd")
        pg_create_data_table(cur, "fd", "cohort_p1", ["age"], "sample_id")
        pg_insert_metadata(cur, "fd", "cohort_p1", "cohort", "demo", "test")
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = '_fd'")
        every_table = [r[0] for r in cur.fetchall()]
        assert "user_roles" in every_table  # the schema really holds bookkeeping

        assert filter_readable_tables(cur, every_table, None, "admin") == ["cohort_p1"]
        assert filter_owned_tables(cur, every_table, None, "admin") == ["cohort_p1"]

"""Let the generalization wizard edit a stored dataset table.

The wizard itself keeps working on a CSV file. For a stored table we:

1. copy the table into a working file and an untouched snapshot, reading every
   value as text, so numbers like "1.50" are not silently rewritten as "1.5";
2. let the wizard steps change only the working file (the database is untouched);
3. on an explicit save, compare working file and snapshot and write back only the
   cells that changed, plus drop the dropped columns, in one transaction.

If someone changed the stored table after it was opened in the wizard, the save
is refused and nothing is written (each update only applies if the stored value
still equals the snapshot).
"""

import pandas as pd
from psycopg2 import sql
from psycopg2.extras import execute_values

from src.dashboard.helpers import filter_owned_tables

SCHEMA = "_fd"
ROW_ID = "rowid"
FAIRSEAL_ROW = "_fairseal_row"


class StaleTableError(Exception):
    """The stored table changed after the wizard copied it."""


def editable_tables(cur, user_id, role):
    """Stored dataset tables this user may change (owner, or any for admins)."""
    cur.execute(
        """
        SELECT m.table_name
        FROM _fd.metadata_tables m
        WHERE EXISTS (
            SELECT 1 FROM information_schema.columns c
            WHERE c.table_schema = '_fd' AND c.table_name = m.table_name
              AND c.column_name = 'rowid')
        ORDER BY m.table_name
        """
    )
    tables = [row[0] for row in cur.fetchall()]
    return sorted(filter_owned_tables(cur, tables, user_id, role))


def table_columns(cur, table):
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
        (SCHEMA, table),
    )
    return [row[0] for row in cur.fetchall()]


def protected_columns(columns):
    """Columns the wizard must never drop, map or score.

    The row number links working file and table; the patient ID column (first
    after the row number, already stored as a hash) is required by the table;
    the fairseal tag links plain rows to their encrypted sensitive values.
    """
    columns = list(columns)
    protected = []
    if ROW_ID in columns:
        protected.append(ROW_ID)
        index = columns.index(ROW_ID)
        if index + 1 < len(columns):
            protected.append(columns[index + 1])
    if FAIRSEAL_ROW in columns:
        protected.append(FAIRSEAL_ROW)
    return protected


def export_table(cur, table):
    """The stored table as text, ordered by row number."""
    columns = table_columns(cur, table)
    if ROW_ID not in columns:
        raise ValueError("table has no row number column")
    cur.execute(
        sql.SQL("SELECT * FROM {}.{} ORDER BY {}").format(
            sql.Identifier(SCHEMA), sql.Identifier(table), sql.Identifier(ROW_ID)
        )
    )
    names = [description[0] for description in cur.description]
    rows = cur.fetchall()
    frame = pd.DataFrame(rows, columns=names, dtype=object)
    return frame.map(lambda value: None if value is None else str(value))


def read_text_csv(path):
    """Read a wizard file keeping every value as text.

    Only an empty cell counts as missing. pandas would also read text such as
    "NA", "null" or "None" as missing: the wizard could then not map a stored
    "NA", and a save changing it would be refused as if someone else had.
    """
    return pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])


def _cell(value):
    return None if pd.isna(value) else str(value)


def plan_changes(snapshot, edited, protected):
    """What the save will do: which columns to drop and which cells to change.

    Refuses edits the wizard cannot legitimately make: removed or added rows,
    new columns, or changes to protected columns.
    """
    if ROW_ID not in snapshot.columns or ROW_ID not in edited.columns:
        raise ValueError("the row number column is missing")
    for column in protected:
        if column not in edited.columns:
            raise ValueError(f"protected column {column} was removed")
    added = [c for c in edited.columns if c not in snapshot.columns]
    if added:
        raise ValueError("the working file has columns the stored table does not")
    before = snapshot.set_index(ROW_ID)
    after = edited.set_index(ROW_ID)
    if before.index.has_duplicates or after.index.has_duplicates:
        raise ValueError("duplicate row numbers")
    if set(before.index) != set(after.index):
        raise ValueError("rows were added or removed; the wizard only changes values")
    after = after.loc[before.index]

    dropped = [c for c in snapshot.columns if c not in edited.columns]
    updates = {}
    for column in after.columns:
        old = before[column].map(_cell)
        new = after[column].map(_cell)
        # Plain Python comparison: two empty cells (None) count as unchanged,
        # unlike pandas, which treats missing values as never equal.
        changed = [row_id for row_id in old.index if old[row_id] != new[row_id]]
        if not changed:
            continue
        if column in protected:
            raise ValueError(f"protected column {column} was changed")
        updates[column] = [(row_id, old[row_id], new[row_id]) for row_id in changed]
    return {"dropped": dropped, "updates": updates}


def apply_changes(cur, table, snapshot_columns, snapshot_row_ids, plan):
    """Write the planned changes. Caller commits, or rolls back on any error."""
    table_id = sql.Identifier(table)
    schema_id = sql.Identifier(SCHEMA)
    # Lock out other writers until commit, then check nobody changed the layout.
    cur.execute(
        sql.SQL("LOCK TABLE {}.{} IN SHARE ROW EXCLUSIVE MODE").format(schema_id, table_id)
    )
    if table_columns(cur, table) != list(snapshot_columns):
        raise StaleTableError("the stored table's columns changed")
    # Rows added after the wizard copied the table were never generalized, and
    # rows removed since then cannot be checked: refuse both.
    cur.execute(
        sql.SQL("SELECT {} FROM {}.{}").format(sql.Identifier(ROW_ID), schema_id, table_id)
    )
    if {int(row[0]) for row in cur.fetchall()} != {int(r) for r in snapshot_row_ids}:
        raise StaleTableError("rows were added to or removed from the stored table")
    changed_cells = 0
    for column, cells in plan["updates"].items():
        column_id = sql.Identifier(column)
        query = sql.SQL(
            "UPDATE {schema}.{table} AS t SET {col} = v.new "
            "FROM (VALUES %s) AS v(rowid, old, new) "
            "WHERE t.rowid = v.rowid AND (t.{col} IS NOT DISTINCT FROM v.old "
            # The working file writes NULL and empty text both as an empty
            # cell, so an empty cell in the copy matches either one.
            "OR (v.old IS NULL AND t.{col} = ''))"
        ).format(schema=schema_id, table=table_id, col=column_id)
        values = [(int(row_id), old, new) for row_id, old, new in cells]
        # One statement per column, so rowcount counts every updated row.
        execute_values(
            cur, query.as_string(cur), values,
            template="(%s::int, %s::text, %s::text)", page_size=len(values),
        )
        if cur.rowcount != len(values):
            raise StaleTableError(f"stored values in {column} changed")
        changed_cells += len(values)
    for column in plan["dropped"]:
        cur.execute(
            sql.SQL("ALTER TABLE {}.{} DROP COLUMN {}").format(
                schema_id, table_id, sql.Identifier(column)
            )
        )
    return {
        "changed_cells": changed_cells,
        "changed_columns": sorted(plan["updates"]),
        "dropped_columns": list(plan["dropped"]),
    }

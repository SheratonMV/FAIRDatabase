"""The runs table and annotations.run_id (sql/005_runs.sql). Every test runs in one
transaction that is rolled back, on the synthetic image of the ``stack`` fixture."""
import contextlib
import json

import psycopg2
import pytest

from app import get_db

from .test_image_flow import stack  # noqa: F401 (fixture)

SHA = "ab" * 32


@contextlib.contextmanager
def _cursor(stack):  # noqa: F811
    with stack["app"].app_context():
        db = get_db()
        try:
            with db.cursor() as cur:
                yield cur
        finally:
            db.rollback()


def _new_run(cur, owner_id, **values):
    columns = {"owner_id": owner_id, "dataset": "spheroid_example", "tool": "cellpose", **values}
    cur.execute(
        f"INSERT INTO _fd.imagehub_runs ({', '.join(columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))}) RETURNING id, status, finished_at",
        tuple(columns.values()),
    )
    return cur.fetchone()


def _violates(cur, sql, params):
    """True when the statement breaks a constraint; the transaction stays usable."""
    cur.execute("SAVEPOINT s")
    try:
        cur.execute(sql, params)
    except (psycopg2.errors.CheckViolation, psycopg2.errors.ForeignKeyViolation):
        cur.execute("ROLLBACK TO SAVEPOINT s")
        return True
    cur.execute("RELEASE SAVEPOINT s")
    return False


def test_a_new_run_is_running_with_no_end_time(stack):  # noqa: F811
    with _cursor(stack) as cur:
        _, status, finished_at = _new_run(
            cur, stack["user_id"], weights_sha256=SHA,
            parameters=json.dumps({"diameter": 30}),
            selection=json.dumps({"filter": {}, "image_ids": [stack["image_id"]]}),
            n_images=1,
        )
        assert status == "running" and finished_at is None


def test_the_table_refuses_inconsistent_runs(stack):  # noqa: F811
    insert = ("INSERT INTO _fd.imagehub_runs (owner_id, dataset, tool, status, finished_at, "
              "weights_sha256) VALUES (%s, 'd', 'cellpose', %s, %s, %s)")
    owner = stack["user_id"]
    with _cursor(stack) as cur:
        assert _violates(cur, insert, (owner, "done", None, SHA))          # closed, no end
        assert _violates(cur, insert, (owner, "running", "2026-01-01", SHA))  # open, has end
        assert _violates(cur, insert, (owner, "paused", None, SHA))        # unknown status
        assert _violates(cur, insert, (owner, "running", None, "ABC"))     # not a sha256
        assert not _violates(cur, insert, (owner, "done", "2026-01-01", SHA))
        assert not _violates(cur, insert, (owner, "failed", "2026-01-01", None))


def test_closing_a_run_sets_its_end_time(stack):  # noqa: F811
    with _cursor(stack) as cur:
        run_id, _, _ = _new_run(cur, stack["user_id"])
        cur.execute(
            "UPDATE _fd.imagehub_runs SET status = 'done', finished_at = now() WHERE id = %s "
            "RETURNING finished_at >= started_at", (run_id,),
        )
        assert cur.fetchone()[0] is True


def test_deleting_a_run_deletes_only_its_annotations(stack):  # noqa: F811
    with _cursor(stack) as cur:
        run_id, _, _ = _new_run(cur, stack["user_id"])
        cur.execute(
            "INSERT INTO _fd.imagehub_annotations (owner_id, image_id, annotator_label, source, "
            "regions, source_file, run_id) VALUES (%s, %s, 'run-x', 'cellpose', '[]', %s, %s) "
            "RETURNING id",
            (stack["user_id"], stack["image_id"], f"run:{run_id}", run_id),
        )
        model_made = cur.fetchone()[0]
        cur.execute("DELETE FROM _fd.imagehub_runs WHERE id = %s", (run_id,))
        cur.execute("SELECT id FROM _fd.imagehub_annotations WHERE image_id = %s",
                    (stack["image_id"],))
        left = {str(row[0]) for row in cur.fetchall()}
        assert stack["annotation_id"] in left       # the hand-drawn one stays
        assert str(model_made) not in left


def test_existing_annotations_have_no_run(stack):  # noqa: F811
    with _cursor(stack) as cur:
        cur.execute("SELECT run_id FROM _fd.imagehub_annotations WHERE id = %s",
                    (stack["annotation_id"],))
        assert cur.fetchone()[0] is None
        cur.execute(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = '_fd' "
            "AND table_name = 'imagehub_annotations' AND column_name = 'run_id'"
        )
        assert cur.fetchone()[0] == "YES"


def test_a_run_needs_a_real_owner(stack):  # noqa: F811
    with _cursor(stack) as cur:
        assert _violates(
            cur, "INSERT INTO _fd.imagehub_runs (owner_id, dataset, tool) VALUES (%s, 'd', 't')",
            ("00000000-0000-0000-0000-000000000000",),
        )


@pytest.mark.parametrize("table", ["imagehub_runs"])
def test_the_runs_table_has_row_level_security_after_lockdown(stack, table):  # noqa: F811
    """fd_lockdown.sql runs after the plugin migrations at boot and covers new tables."""
    with _cursor(stack) as cur:
        cur.execute(
            "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = '_fd' AND c.relname = %s", (table,),
        )
        assert cur.fetchone()[0] is True

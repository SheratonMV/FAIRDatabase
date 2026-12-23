"""DELETE /imagehub/api/runs/<id> against the throwaway stack, on the synthetic world
of test_runs_start_db: a run is started and imported for real, then deleted."""
import os
import uuid

import pytest

from app import get_db
from plugins.imagehub import runs

from .test_runs_import_db import _import, _results, _start, _write, emails  # noqa: F401
from .test_runs_start_db import world  # noqa: F401


def _client(world, who):  # noqa: F811
    client = world["app"].test_client()
    with client.session_transaction() as session:
        session["user"] = world["ids"][who]
    return client


def _imported_run(world):  # noqa: F811
    folder, manifest = _start(world)
    _write(folder, _results(manifest, metrics=False))
    assert _import(world, folder, "--apply").exit_code == 0
    return folder, manifest["run_id"]


def _counts(world, run_id):  # noqa: F811
    with world["app"].app_context():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT count(*) FROM _fd.imagehub_runs WHERE id = %s", (run_id,))
            runs_left = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM _fd.imagehub_annotations WHERE run_id = %s", (run_id,))
            from_run = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM _fd.imagehub_annotations a JOIN _fd.imagehub_images i "
                        "ON i.id = a.image_id WHERE i.experiment = %s AND a.run_id IS NULL",
                        (world["group"],))
            by_hand = cur.fetchone()[0]
        db.rollback()
    return runs_left, from_run, by_hand


def test_the_owner_deletes_a_run_with_its_annotations_and_folder(emails):
    folder, run_id = _imported_run(emails)
    assert _counts(emails, run_id) == (1, 3, 4)
    response = _client(emails, "a").delete(f"/imagehub/api/runs/{run_id}", json={})
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"deleted": run_id, "annotations_removed": 3,
                                   "folder_removed": True}
    assert _counts(emails, run_id) == (0, 0, 4)          # the hand-made ones stay
    assert not os.path.exists(folder)
    with emails["app"].app_context():
        assert runs.find_model(emails["sha"]) is not None  # the weights stay
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT before_state FROM _fd.plugin_audit WHERE resource = 'imagehub_runs' "
                        "AND action = 'delete' AND actor = %s", (emails["ids"]["a"],))
            (before,) = cur.fetchone()
        db.rollback()
    assert before["id"] == run_id and before["status"] == "done" and before["annotations"] == 3


def test_a_running_run_is_refused_until_it_is_closed(emails):
    folder, manifest = _start(emails)
    run_id = manifest["run_id"]
    client = _client(emails, "a")
    response = client.delete(f"/imagehub/api/runs/{run_id}", json={})
    assert response.status_code == 409, response.get_json()
    assert "still running" in response.get_json()["error"]
    assert _counts(emails, run_id) == (1, 0, 4) and os.path.exists(folder)

    _write(folder, {"format": "imagehub-results/1", "run_id": run_id, "status": "failed",
                    "error": "stopped by hand", "images": []})
    assert _import(emails, folder, "--apply").exit_code == 0
    response = client.delete(f"/imagehub/api/runs/{run_id}", json={})
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"deleted": run_id, "annotations_removed": 0,
                                   "folder_removed": True}
    assert not os.path.exists(folder)


def test_another_curator_cannot_delete_the_run(emails):
    folder, run_id = _imported_run(emails)
    response = _client(emails, "b").delete(f"/imagehub/api/runs/{run_id}", json={})
    assert response.status_code == 403
    assert _counts(emails, run_id) == (1, 3, 4) and os.path.exists(folder)


def test_an_admin_can_delete_anyones_run(emails):
    _, run_id = _imported_run(emails)
    response = _client(emails, "admin").delete(f"/imagehub/api/runs/{run_id}", json={})
    assert response.status_code == 200
    assert _counts(emails, run_id)[:2] == (0, 0)


def test_a_run_that_does_not_exist_is_404(emails):
    response = _client(emails, "a").delete(f"/imagehub/api/runs/{uuid.uuid4()}", json={})
    assert response.status_code == 404 and response.get_json() == {"error": "not found"}


def test_a_run_whose_folder_is_gone_is_still_deleted(emails):
    folder, run_id = _imported_run(emails)
    for name in os.listdir(folder):
        os.remove(os.path.join(folder, name))
    os.rmdir(folder)
    response = _client(emails, "a").delete(f"/imagehub/api/runs/{run_id}", json={})
    assert response.status_code == 200 and response.get_json()["folder_removed"] is False


@pytest.mark.parametrize("bad", ["../keep", "keep", ""])
def test_remove_run_folder_takes_only_a_run_id(tmp_path, bad):
    (tmp_path / "runs").mkdir()
    (tmp_path / "keep").mkdir()
    with pytest.raises(ValueError):
        runs.remove_run_folder(bad, run_dir=str(tmp_path / "runs"))
    assert (tmp_path / "keep").is_dir()

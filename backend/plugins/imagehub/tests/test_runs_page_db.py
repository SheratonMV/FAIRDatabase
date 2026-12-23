"""The image page and the image API show which run made an annotation: the model
name, the short weights sha256 and the parameters. Synthetic world of
test_runs_start_db; the run is started and imported for real."""
import json
import re

from .test_runs_delete_db import _client
from .test_runs_import_db import _import, _results, _start, _write, emails  # noqa: F401
from .test_runs_start_db import world  # noqa: F401


def _imported(world, parameters):  # noqa: F811
    world["params"].write_text(json.dumps(parameters))
    folder, manifest = _start(world)
    _write(folder, _results(manifest, metrics=False))
    assert _import(world, folder, "--apply").exit_code == 0
    return manifest["run_id"], manifest["images"][0]["image_id"]


def _run_block(page, run_id):
    match = re.search(rf'<div class="small text-muted" data-run="{run_id}">(.*?)</div>', page, re.S)
    assert match, page
    return " ".join(match.group(1).split())


def test_the_page_shows_the_run_behind_an_annotation(emails):
    run_id, image_id = _imported(emails, {"diameter": 30, "flow_threshold": 0.4})
    page = _client(emails, "a").get(f"/imagehub/ui/images/{image_id}").get_data(as_text=True)
    block = _run_block(page, run_id)
    assert f"Run {run_id[:8]}: cellpose (cellpose 3.1.1), done" in block
    assert (f'Model organoid, sha256 <code title="{emails["sha"]}">{emails["sha"][:12]}</code>'
            in block)
    assert "Parameters: <code>diameter=30</code>, <code>flow_threshold=0.4</code>" in block
    assert f"run-{run_id[:8]}: 2 regions" in page
    assert "GT: 1 region\n" in page and "1 regions" not in page
    # The hand-made annotation on this image shows its file, not a run.
    assert "gt-1.json" in page and page.count("data-run=") == 1


def test_parameters_are_escaped(emails):
    run_id, image_id = _imported(emails, {"note": "<b>bold</b>"})
    page = _client(emails, "a").get(f"/imagehub/ui/images/{image_id}").get_data(as_text=True)
    block = _run_block(page, run_id)
    assert "<b>" not in block and "note=" in block


def test_the_api_gives_the_run_with_each_annotation(emails):
    run_id, image_id = _imported(emails, {"diameter": 30})
    data = _client(emails, "a").get(f"/imagehub/api/images/{image_id}").get_json()
    by_label = {a["annotator_label"]: a for a in data["annotations"]}
    made = by_label[f"run-{run_id[:8]}"]
    assert made["run_id"] == run_id
    assert made["run"] == {"id": run_id, "tool": "cellpose", "tool_version": "cellpose 3.1.1",
                           "model_name": "organoid", "weights_sha256": emails["sha"],
                           "parameters": {"diameter": 30}, "status": "done"}
    assert by_label["GT"]["run_id"] is None and by_label["GT"]["run"] is None

"""``flask imagehub init``: drafting a dataset config from a sheet and image names.

Synthetic folders, zips and sheets only, made in the test's own folder. No
database: the command is called on a bare blueprint.
"""
import csv
import io
import os
import re
import zipfile

import pytest
import yaml
from flask import Blueprint, Flask
from openpyxl import Workbook

from plugins.imagehub import cli, config, draft
from plugins.imagehub.draft import Column, DraftError, build_draft, describe, field_name, sensitive
from plugins.imagehub.ingest import walk_images
from plugins.imagehub.rules import parse_filename
from plugins.imagehub.tests import leaf

GUIDS = ["E58008D4-0662-4C6A-A2CF-C3CFE1ACB29A", "0FCF9CFB-87B4-43F3-A013-DB6E199E7641",
         "8F66113A-092D-4347-B4E7-590716069EAF"]


def _book(path, sheets):
    """``{sheet: [header row, rows...]}`` -> xlsx."""
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    book.save(path)
    return path


def _plate(disk, *, extra_names=(), nested=False):
    """A plate like the BBBC022 tutorial pack: wells x sites, a GUID in each name,
    and a sheet with one row per image that names its file."""
    rows = [["Plate", "Well", "Site", "Compound", "Concentration (mM)", "Role", "File name"]]
    compounds = {"D15": ("mock", None, "control"), "C07": ("cytochalasin B", 5.21, "compound"),
                 "G16": ("etoposide", 4.25, "compound")}
    inner = io.BytesIO()
    with zipfile.ZipFile(os.path.join(disk, "plate.zip"), "w") as outer, \
            zipfile.ZipFile(inner, "w") as nested_zip:
        for w, (well, (compound, conc, role)) in enumerate(compounds.items()):
            for site in range(1, 4):
                name = f"IXMtest_{well}_s{site}_w1{GUIDS[(w + site) % 3]}.tif"
                rows.append([20585, well, site, compound, conc, role, name])
                target = nested_zip if nested and site == 3 else outer
                target.writestr(f"plate_20585/{name}", b"tif")
        for name in extra_names:
            outer.writestr(f"plate_20585/{name}", b"tif")
        outer.writestr("plate_20585/readme.txt", "not an image")
    if nested:
        with zipfile.ZipFile(os.path.join(disk, "plate.zip"), "a") as outer:
            outer.writestr("plate_20585/more.zip", inner.getvalue())
    _book(os.path.join(disk, "samples.xlsx"), {"samples": rows})
    return rows


@pytest.fixture
def plate(tmp_path):
    _plate(str(tmp_path))
    return str(tmp_path)


@pytest.fixture
def leaves(tmp_path):
    leaf.make_disk(str(tmp_path))
    leaf.make_workbook(tmp_path / "leaves.xlsx")
    return str(tmp_path)


def _as_folder(disk, name="leaves"):
    with zipfile.ZipFile(os.path.join(disk, f"{name}.zip")) as zf:
        zf.extractall(os.path.join(disk, name))
    os.remove(os.path.join(disk, f"{name}.zip"))


# ── the plate: key is the whole file name ─────────────────────────────────────

def test_a_column_of_file_names_is_the_key_and_every_image_links(plate):
    result = build_draft("plate", "plate.zip", "samples.xlsx", plate)
    raw = yaml.safe_load(result.yaml)
    pattern = raw["images"]["filename"]["pattern"]
    assert pattern == r"^(?P<file_name>IXMtest_(?P<well>[A-Z]+\d+)_s(?P<site>\d+)_[0-9A-Za-z-]+\.tif)$"
    assert raw["images"]["filename"]["fields"] == {
        "file_name": {"groups": ["file_name"]}, "well": {"groups": ["well"]},
        "site": {"groups": ["site"], "type": "int"}}
    assert raw["images"]["match"] == {"keys": [{"image": "file_name", "sample": "file_name"}]}
    assert raw["images"]["extensions"] == [".tif"]
    assert raw["images"]["archives"] == [{"zip": "plate.zip", "folder_level": 1}]
    assert raw["metadata"]["source"] == "samples.xlsx" and raw["metadata"]["required"] == ["file_name"]
    s = result.summary
    assert (s["images"], s["matching"], s["rows_linked"], s["images_linked"]) == (9, 9, 9, 9)
    assert s["key"].column.header == "File name" and s["key"].names_found == 1
    # Well is also in every name, but nine images share three wells.
    assert [k.column.header for k in s["keys"]][:2] == ["File name", "Well"]
    assert s["other_files"] == {".txt": 1}


def test_filters_are_text_columns_with_few_values(plate):
    raw = yaml.safe_load(build_draft("plate", "plate.zip", "samples.xlsx", plate).yaml)
    # Plate has one value; Site and Concentration are numbers; File name is the key.
    assert [(f["param"], f["field"], f["type"], f["label"]) for f in raw["ui"]["filters"]] == [
        ("well", "sample.well", "select", "Well"),
        ("compound", "sample.compound", "select", "Compound"),
        ("role", "sample.role", "select", "Role"),
    ]


def test_more_than_twenty_values_is_no_filter(tmp_path):
    rows = [["Sample", "Batch"]] + [[f"S{i:02d}", f"batch {chr(97 + i % 21)}"] for i in range(42)]
    _book(tmp_path / "s.xlsx", {"s": rows})
    with zipfile.ZipFile(tmp_path / "i.zip", "w") as zf:
        for sample, _ in rows[1:]:
            zf.writestr(f"run/{sample}_x.png", b"p")
    result = build_draft("many", "i.zip", "s.xlsx", str(tmp_path))
    assert "ui" not in yaml.safe_load(result.yaml)
    assert "Filters: none" in "\n".join(describe(result.summary))


def test_the_draft_has_an_empty_exclude_and_a_working_export(plate):
    result = build_draft("plate", "plate.zip", "samples.xlsx", plate)
    assert "  # List sensitive columns here" in result.yaml
    export = yaml.safe_load(result.yaml)["export"]
    assert export["exclude"] == []
    names = [c["name"] for s in export["sections"] for c in s["columns"]]
    assert len(names) == len(set(names))
    # Each sheet column once; one that is also an image field comes from the name.
    assert {"file_name", "well", "site", "plate", "compound", "concentration", "role"} <= set(names)
    assert result.dataset.export["sections"]
    assert describe(result.summary)[-1].startswith("Before the first export: check the sheet for sensitive")


def test_names_of_another_form_are_listed(tmp_path):
    _plate(str(tmp_path), extra_names=["overview.tif", "IXMtest_D15_thumb.tif"])
    result = build_draft("plate", "plate.zip", "samples.xlsx", str(tmp_path))
    s = result.summary
    assert s["images"] == 11 and s["matching"] == 9
    assert s["not_matching"] == ["IXMtest_D15_thumb.tif", "overview.tif"]
    text = "\n".join(describe(s))
    assert "Files that match the pattern: 9 of 11 (82%)." in text
    assert "    overview.tif" in text


def test_images_in_a_zip_in_the_zip_are_read_and_reported(tmp_path):
    _plate(str(tmp_path), nested=True)
    result = build_draft("plate", "plate.zip", "samples.xlsx", str(tmp_path))
    assert result.summary["images"] == 9 and result.summary["nested"] == 3
    assert "3 images are inside a zip within a zip" in "\n".join(describe(result.summary))


# ── the leaf discs: key is part of the name ───────────────────────────────────

LEAF_PATTERN = r"^(?P<sample_id>LEAF-\d+)_day(?P<day>\d+)_(?P<part3>[a-z]+)\.png$"


def test_leaf_discs_from_a_zip(leaves):
    result = build_draft("leaf_draft", "leaves.zip", "leaves.xlsx", leaves)
    raw = yaml.safe_load(result.yaml)
    assert raw["images"]["filename"]["pattern"] == LEAF_PATTERN
    assert raw["images"]["filename"]["fields"]["day"] == {"groups": ["day"], "type": "int"}
    assert raw["images"]["match"]["keys"] == [{"image": "sample_id", "sample": "sample_id"}]
    assert raw["metadata"]["fields"]["sample_id"] == {"header": "Sample ID", "strip": True}
    assert raw["metadata"]["fields"]["dose"] == {"header": "Dose (g/m2)"}
    s = result.summary
    # LEAF-0005 has no photos; LEAF-0099 is not in the sheet.
    assert (s["matching"], s["rows_linked"], s["rows_with_key"], s["images_linked"]) == (17, 4, 5, 16)


def test_leaf_discs_from_a_folder_give_a_folder_archive_the_catalog_reads(leaves):
    _as_folder(leaves)
    result = build_draft("leaf_draft", "leaves", "leaves.xlsx", leaves)
    raw = yaml.safe_load(result.yaml)
    assert raw["images"]["archives"] == [{"folder": "leaves", "folder_level": 1}]
    assert raw["images"]["filename"]["pattern"] == LEAF_PATTERN
    walked = walk_images(leaves, dataset=result.dataset)
    assert len(walked["images"]) == 17 and walked["unparsed"] == []
    assert {i["folder"] for i in walked["images"]} == {leaf.TRIAL}


def test_a_folder_with_loose_images_and_zips_lists_both(leaves):
    _as_folder(leaves)
    os.makedirs(os.path.join(leaves, "leaves", "extra"))
    with zipfile.ZipFile(os.path.join(leaves, "leaves", "extra", "day5.zip"), "w") as zf:
        zf.writestr("Trial 2027/LEAF-0001_day05_top.png", leaf.png(5))
    result = build_draft("leaf_draft", "leaves", "leaves.xlsx", leaves)
    assert yaml.safe_load(result.yaml)["images"]["archives"] == [
        {"folder": "leaves", "folder_level": 1},
        {"zip": "leaves/extra/day5.zip", "folder_level": 1},
    ]
    walked = walk_images(leaves, dataset=result.dataset)
    assert len(walked["images"]) == 18 and walked["nested"] == []


def test_a_person_column_gets_no_filter_and_the_summary_says_why(leaves):
    result = build_draft("leaf_draft", "leaves.zip", "leaves.xlsx", leaves)
    filters = [f["label"] for f in yaml.safe_load(result.yaml)["ui"]["filters"]]
    assert filters == ["Plot", "Species", "Fertiliser"]
    assert result.summary["left_out"] == [("Grower", "may hold people's names")]
    assert "Grower (may hold people's names)" in "\n".join(describe(result.summary))


def test_the_folder_level_is_the_first_that_differs(tmp_path):
    leaf.make_workbook(tmp_path / "leaves.xlsx")
    with zipfile.ZipFile(tmp_path / "leaves.zip", "w") as zf:
        for trial in ("A", "B"):
            zf.writestr(f"all trials/{trial}/LEAF-0001_day01_top.png", b"p")
            zf.writestr(f"all trials/{trial}/LEAF-0002_day01_top.png", b"p")
    archives = yaml.safe_load(build_draft("l", "leaves.zip", "leaves.xlsx", str(tmp_path)).yaml)["images"]["archives"]
    assert archives == [{"zip": "leaves.zip", "folder_level": 2}]


# ── sheets ────────────────────────────────────────────────────────────────────

def test_a_csv_sheet(leaves):
    with open(os.path.join(leaves, "leaves.csv"), "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Sample ID", "Plot"])
        writer.writerows([[f"LEAF-000{n}", "north"] for n in range(1, 5)] + [["", ""]])
    result = build_draft("leaf_csv", "leaves.zip", "leaves.csv", leaves)
    assert result.summary["rows"] == 4 and result.summary["rows_linked"] == 4
    assert yaml.safe_load(result.yaml)["metadata"]["source"] == "leaves.csv"


def test_sheet_name_picks_a_sheet_and_other_sheets_are_mentioned(tmp_path):
    rows = _plate(str(tmp_path))
    _book(tmp_path / "samples.xlsx", {"Legend": [["Column", "Meaning"], ["Well", "plate position"]],
                                      "samples": rows})
    default = build_draft("plate", "plate.zip", "samples.xlsx", str(tmp_path))
    assert default.summary["sheet"] == "Legend" and default.summary["key"] is None
    assert "use --sheet-name" in "\n".join(describe(default.summary))
    chosen = build_draft("plate", "plate.zip", "samples.xlsx", str(tmp_path), sheet_name="samples")
    assert chosen.summary["sheet"] == "samples" and chosen.summary["rows_linked"] == 9
    with pytest.raises(DraftError, match="no sheet 'Samples'; sheets: Legend, samples"):
        build_draft("plate", "plate.zip", "samples.xlsx", str(tmp_path), sheet_name="Samples")


def test_without_a_key_the_draft_is_still_valid(tmp_path):
    _book(tmp_path / "s.xlsx", {"s": [["Donor", "Notes"], ["a", "x"], ["b", "y"]]})
    with zipfile.ZipFile(tmp_path / "i.zip", "w") as zf:
        zf.writestr("run/img_001.png", b"p")
        zf.writestr("run/img_002.png", b"p")
    result = build_draft("nokey", "i.zip", "s.xlsx", str(tmp_path))
    raw = yaml.safe_load(result.yaml)
    assert "match" not in raw["images"]
    assert raw["images"]["filename"]["pattern"] == r"^img_(?P<part2>\d+)\.png$"
    assert "Match key: none" in "\n".join(describe(result.summary))


def test_upper_case_extensions_set_ignore_case(tmp_path):
    _book(tmp_path / "s.xlsx", {"s": [["Sample"], ["A1"], ["A2"]]})
    with zipfile.ZipFile(tmp_path / "i.zip", "w") as zf:
        zf.writestr("run/A1.TIF", b"p")
        zf.writestr("run/A2.tif", b"p")
    result = build_draft("caps", "i.zip", "s.xlsx", str(tmp_path))
    raw = yaml.safe_load(result.yaml)
    assert raw["images"]["extensions"] == [".tif"]
    assert raw["images"]["filename"]["ignore_case"] is True
    assert result.summary["matching"] == 2 and parse_filename(result.dataset, "A1.TIF")


# ── input that cannot be used ─────────────────────────────────────────────────

@pytest.mark.parametrize("args, message", [
    (("Bad-Id", "plate.zip", "samples.xlsx"), "an id is 1-40 characters"),
    (("plate\n", "plate.zip", "samples.xlsx"), "an id is 1-40 characters"),
    (("plate", "nothere.zip", "samples.xlsx"), "nothere.zip: not found"),
    (("plate", "samples.xlsx", "samples.xlsx"), "give a folder or a .zip"),
    (("plate", "plate.zip", "plate.zip"), "give an .xlsx or .csv"),
])
def test_unusable_input_is_refused_in_plain_words(plate, args, message):
    with pytest.raises(DraftError, match=re.escape(message)):
        build_draft(*args, plate)


@pytest.mark.parametrize("sheet", ["{outside}", "../outside.xlsx", "."])
def test_files_off_the_data_disk_are_refused(tmp_path, sheet):
    disk = tmp_path / "disk"
    disk.mkdir()
    _plate(str(disk))
    outside = tmp_path / "outside.xlsx"
    outside.write_bytes((disk / "samples.xlsx").read_bytes())
    with pytest.raises(DraftError, match="not on the data disk"):
        build_draft("plate", "plate.zip", sheet.format(outside=outside), str(disk))


def test_a_zip_without_images(tmp_path):
    _book(tmp_path / "s.xlsx", {"s": [["Sample"], ["A1"]]})
    with zipfile.ZipFile(tmp_path / "i.zip", "w") as zf:
        zf.writestr("notes.txt", "x")
    with pytest.raises(DraftError, match=r"no image files found \(.txt \(1\)\)"):
        build_draft("empty", "i.zip", "s.xlsx", str(tmp_path))


# ── small parts ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("header, expected", [
    ("Sample ID", "sample_id"),
    ("Dose (g/m2)", "dose"),
    ("Concentration (unit as in BBBC022 metadata)", "concentration"),
    ("(mM)", "mm"),
    ("Bénine's café", "benine_s_cafe"),
    ("2nd stain", "c_2nd_stain"),
    ("???", "column"),
])
def test_field_names(header, expected):
    assert field_name(header, set()) == expected


def test_field_names_are_unique():
    used = set()
    assert [field_name(h, used) for h in ("Well", "well", "Well (old)")] == ["well", "well_2", "well_3"]


def _column(header, *values):
    return Column(header, "x", list(values))


@pytest.mark.parametrize("column, reason", [
    (_column("Grower", "north", "south"), "names"),
    (_column("Imaged by", "a", "b"), "names"),
    (_column("Name", "a", "b"), "names"),
    (_column("Contact", "a@lab.org", "b@lab.org"), "names"),
    (_column("Responsible", "x", "y"), "names"),
    (_column("Team", "Ann Example", "Bob Example"), "names"),
    (_column("Notes", "ok", "bad"), "free text"),
    (_column("Remark", "a", "b"), "free text"),
    (_column("Status", "looked fine on day one but not later", "no growth seen in this well at all")
     , "free text"),
    (_column("Patient code", "a", "b"), "names"),
    (_column("Barcode", "a", "b"), "id or code"),
    (_column("SampleNr", "1", "2"), "id or code"),
    (_column("Tube", "T-0012", "T-0099"), "id or code"),
])
def test_columns_that_may_be_sensitive(column, reason):
    assert reason in sensitive(column)


@pytest.mark.parametrize("column", [
    _column("Compound name", "Retinol", "Chelidonine"),
    _column("File name", "a.tif", "b.tif"),
    _column("Well", "D15", "C07"),
    _column("Role", "compound", "mock (control)"),
    _column("Species", "Fagus sylvatica", "Quercus robur"),
    _column("Plot", "north", "south"),
])
def test_ordinary_columns_are_not_sensitive(column):
    assert sensitive(column) is None


def test_every_draft_passes_the_config_loader(plate, monkeypatch):
    seen = []
    real = config.Dataset

    def spy(raw, source):
        seen.append(source)
        return real(raw, source)

    monkeypatch.setattr(draft.config, "Dataset", spy)
    build_draft("plate", "plate.zip", "samples.xlsx", plate)
    assert seen == ["plate.yaml (draft)"]


# ── the command ───────────────────────────────────────────────────────────────

@pytest.fixture
def command(plate, tmp_path, monkeypatch):
    """``flask imagehub init`` on a bare blueprint; datasets/local/ in tmp_path."""
    blueprint = Blueprint("imagehub", __name__)
    cli.register(blueprint)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    local = tmp_path / "local"
    monkeypatch.setattr(cli.ingest, "DISK_ROOT", plate)
    monkeypatch.setattr(config, "DATASET_DIRS", (config.DATASET_DIRS[0], str(local)))

    def invoke(*args):
        return app.test_cli_runner().invoke(args=[
            "imagehub", "init", "--images", "plate.zip", "--sheet", "samples.xlsx", *args])
    invoke.local = local
    return invoke


def test_the_command_prints_and_saves_nothing_without_write(command):
    result = command("--dataset", "plate")
    assert result.exit_code == 0, result.output
    assert result.output.startswith("# Drafted by flask imagehub init")
    assert "Sheet rows linked to an image: 9 of 9 (100%)." in result.output
    assert "Nothing saved. Add --write" in result.output
    assert not command.local.exists()


def test_write_saves_and_refuses_to_overwrite_without_force(command):
    target = command.local / "plate.yaml"
    result = command("--dataset", "plate", "--write")
    assert result.exit_code == 0, result.output
    assert f"Saved to {target}" in result.output and "id: plate" not in result.output
    assert config.load_file(str(target)).id == "plate"

    target.write_text("# my own edits\n")
    again = command("--dataset", "plate", "--write")
    assert again.exit_code == 1 and "add --force to replace it" in again.output
    assert target.read_text() == "# my own edits\n"
    forced = command("--dataset", "plate", "--write", "--force")
    assert forced.exit_code == 0 and target.read_text().startswith("# Drafted by")


def test_the_id_of_a_shipped_example_is_refused(command):
    result = command("--dataset", "spheroid_example", "--write")
    assert result.exit_code == 1 and "id of a shipped example" in result.output
    assert not command.local.exists()


def test_input_errors_are_messages_not_tracebacks(command):
    result = command("--dataset", "plate", "--sheet-name", "nope")
    assert result.exit_code == 1
    assert "Error: samples.xlsx: no sheet 'nope'; sheets: samples" in result.output

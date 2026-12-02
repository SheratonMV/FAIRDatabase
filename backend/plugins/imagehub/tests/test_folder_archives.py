"""A folder of loose images as an ``images.archives`` entry, read like a zip by
the config loader, the catalog, upload and export. Synthetic leaf disc data
(tests/leaf.py) laid out as a folder. No database."""
import copy
import os
import zipfile

import pytest

from plugins.imagehub import config
from plugins.imagehub.export import ImageReader
from plugins.imagehub.ingest import FolderArchive, image_folders, read_member, walk_images
from plugins.imagehub.tests import leaf

TRIAL = leaf.TRIAL


def _raw(archives):
    raw = copy.deepcopy(leaf.dataset().raw)
    raw["images"]["archives"] = archives
    return raw


def _folder_dataset(**extra):
    return config.Dataset(_raw([{"folder": "leaves", "folder_level": 1, **extra}]), "folder")


def _folder_disk(tmp_path):
    """The leaf photos as loose files in leaves/<trial>/, the same as leaves.zip."""
    leaf.make_disk(str(tmp_path))
    with zipfile.ZipFile(tmp_path / "leaves.zip") as zf:
        zf.extractall(tmp_path / "leaves")
    os.remove(tmp_path / "leaves.zip")
    return str(tmp_path)


# ── config ────────────────────────────────────────────────────────────────────

def test_the_loader_takes_a_folder():
    ds = _folder_dataset()
    assert config.archive_name(ds.images["archives"][0]) == "leaves"


@pytest.mark.parametrize("archive, message", [
    ({"zip": "a.zip", "folder": "a", "folder_level": 1}, "exactly one of zip, folder"),
    ({"folder_level": 1}, "exactly one of zip, folder"),
    ({"folder": "/abs/leaves", "folder_level": 1}, "relative to the data root"),
    ({"folder": "../leaves", "folder_level": 1}, "relative to the data root"),
    ({"folder": "leaves"}, "missing key folder_level"),
])
def test_the_loader_refuses_a_wrong_archive(archive, message):
    with pytest.raises(config.ConfigError, match=message):
        config.Dataset(_raw([archive]), "wrong")


def test_the_same_folder_twice_is_refused():
    archive = {"folder": "leaves", "folder_level": 1}
    with pytest.raises(config.ConfigError, match="listed twice"):
        config.Dataset(_raw([archive, dict(archive)]), "twice")


# ── catalog ───────────────────────────────────────────────────────────────────

def test_a_folder_is_catalogued_like_the_zip(tmp_path):
    (tmp_path / "z").mkdir()
    (tmp_path / "f").mkdir()
    leaf.make_disk(str(tmp_path / "z"))
    from_zip = walk_images(str(tmp_path / "z"), dataset=leaf.dataset())
    from_folder = walk_images(_folder_disk(tmp_path / "f"), dataset=_folder_dataset())
    key = lambda i: (i["source_member"], i["folder"], i["sample_id"], i["day"], i["side"], i["size_bytes"])
    assert sorted(map(key, from_folder["images"])) == sorted(map(key, from_zip["images"]))
    assert {i["source_zip"] for i in from_folder["images"]} == {"leaves"}
    assert {i["folder"] for i in from_folder["images"]} == {TRIAL}
    assert from_folder["unparsed"] == [] and from_folder["missing_zips"] == []


def test_a_missing_folder_is_reported(tmp_path):
    walked = walk_images(str(tmp_path), dataset=_folder_dataset())
    assert walked["missing_zips"] == ["leaves"] and walked["images"] == []


def test_a_zip_in_a_folder_is_reported_unless_it_is_listed_itself(tmp_path):
    disk = _folder_disk(tmp_path)
    with zipfile.ZipFile(tmp_path / "leaves" / "more.zip", "w") as zf:
        zf.writestr(f"{TRIAL}/LEAF-0001_day05_top.png", leaf.png(1))
    walked = walk_images(disk, dataset=_folder_dataset())
    assert [n[:2] for n in walked["nested"]] == [("leaves", "more.zip")]

    both = config.Dataset(_raw([{"folder": "leaves", "folder_level": 1},
                                {"zip": "leaves/more.zip", "folder_level": 1}]), "both")
    walked = walk_images(disk, dataset=both)
    assert walked["nested"] == []
    assert [i["original_name"] for i in walked["images"] if i["source_zip"] == "leaves/more.zip"] \
        == ["LEAF-0001_day05_top.png"]


def test_image_folders_of_a_folder(tmp_path):
    folders = image_folders(_folder_disk(tmp_path), dataset=_folder_dataset(group="Lab A"))
    assert [(f["zip"], f["folder"], f["family"], f["images"]) for f in folders] \
        == [("leaves", TRIAL, "Lab A", 17)]


# ── upload and export: reading the bytes ──────────────────────────────────────

def test_read_member_and_the_export_reader_read_from_a_folder(tmp_path):
    disk = _folder_disk(tmp_path)
    member = f"{TRIAL}/LEAF-0002_day03_top.png"
    content = (tmp_path / "leaves" / TRIAL / "LEAF-0002_day03_top.png").read_bytes()
    assert read_member("leaves", member, disk) == content
    reader = ImageReader(disk)
    try:
        image = {"storage_path": None, "source_zip": "leaves", "source_member": member}
        assert reader.read(image) == content
    finally:
        reader.close()


@pytest.mark.parametrize("member", ["../secret.txt", "/etc/hostname", f"{TRIAL}/../../secret.txt",
                                    f"{TRIAL}/no such photo.png", TRIAL])
def test_a_member_cannot_leave_the_folder_or_be_missing(tmp_path, member):
    disk = _folder_disk(tmp_path)
    (tmp_path / "secret.txt").write_text("not yours")
    with pytest.raises(KeyError):
        read_member("leaves", member, disk)


def test_a_missing_folder_reads_as_disk_not_connected(tmp_path):
    reader = ImageReader(str(tmp_path))
    with pytest.raises(FileNotFoundError):
        reader.read({"storage_path": None, "source_zip": "leaves", "source_member": "x.png"})


def test_folder_archive_lists_like_a_zip(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "two.png").write_bytes(b"22")
    (tmp_path / "one.png").write_bytes(b"1")
    with FolderArchive(str(tmp_path)) as archive:
        assert [(m.filename, m.file_size) for m in archive.infolist()] == [("one.png", 1), ("b/two.png", 2)]
        assert archive.namelist() == ["one.png", "b/two.png"]


def test_folder_archive_skips_broken_links_and_links_out_of_the_folder(tmp_path):
    folder = tmp_path / "leaves"
    folder.mkdir()
    (folder / "one.png").write_bytes(b"1")
    (tmp_path / "secret.txt").write_text("not yours")
    os.symlink(tmp_path / "gone.png", folder / "broken.png")
    os.symlink(tmp_path / "secret.txt", folder / "out.png")
    with FolderArchive(str(folder)) as archive:
        assert archive.namelist() == ["one.png"]

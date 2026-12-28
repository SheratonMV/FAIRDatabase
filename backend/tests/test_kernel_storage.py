"""kernel.storage.download_object: hand a stored file to Flask, inside the same
bucket-ownership fence as the other storage helpers."""
from unittest.mock import MagicMock, patch

import pytest

from kernel import storage


def _client(download):
    # Stands in for the whole Supabase extension: its real `client` needs a
    # running Flask app.
    extension = MagicMock()
    extension.client.storage.from_.return_value.download = download
    return extension


def test_returns_the_stored_bytes():
    extension = _client(MagicMock(return_value=b"locked"))
    with patch.object(storage, "supabase_extension", extension):
        assert storage.download_object("demo-files/run_1/a.bin") == b"locked"
    bucket = extension.client.storage.from_
    bucket.assert_called_once_with("demo-files")
    bucket.return_value.download.assert_called_once_with("run_1/a.bin")


def test_a_plugin_cannot_read_another_plugins_bucket():
    with patch.object(storage, "current_plugin", return_value="other"):
        with pytest.raises(PermissionError):
            storage.download_object("demo-files/run_1/a.bin")


@pytest.mark.parametrize("path", ["", "demo-files", "demo-files/"])
def test_a_path_without_bucket_and_key_gives_nothing(path):
    assert storage.download_object(path) is None


def test_a_failed_download_gives_nothing():
    extension = _client(MagicMock(side_effect=RuntimeError("storage down")))
    with patch.object(storage, "supabase_extension", extension):
        assert storage.download_object("demo-files/run_1/a.bin") is None

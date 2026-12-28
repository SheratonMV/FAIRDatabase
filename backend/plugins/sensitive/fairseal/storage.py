import json
import os
from pathlib import Path
import re
import tempfile

from .crypto import unprotect_private_key
from .dataset import csv_bytes, read_csv
from .errors import FairsealError


_DATASET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def default_home():
    return Path(os.environ.get("FAIRSEAL_HOME", Path.home() / ".fairseal"))


def validate_dataset_name(name):
    if not isinstance(name, str) or not _DATASET_NAME.fullmatch(name) or ".." in name:
        raise FairsealError("dataset name must contain only letters, digits, _, ., or -")
    return name


def atomic_write(path, data, private=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if private:
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class FairsealStore:
    def __init__(self, home=None):
        self.home = Path(home) if home is not None else default_home()
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def identity_path(self):
        return self.home / "identity.fsk"

    @property
    def mappings_path(self):
        return self.home / "datasets.json"

    def _mappings(self):
        try:
            value = json.loads(self.mappings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise FairsealError("local dataset metadata is invalid") from exc
        if not isinstance(value, dict):
            raise FairsealError("local dataset metadata is invalid")
        return value

    def save_dataset_mapping(self, dataset, table, tables=None):
        validate_dataset_name(dataset)
        validate_dataset_name(table)
        tables = list(tables or [table])
        if not tables or any(not isinstance(item, str) for item in tables):
            raise FairsealError("core upload returned invalid table names")
        for name in tables:
            validate_dataset_name(name)
        mappings = self._mappings()
        mappings[dataset] = {"table": table, "tables": tables}
        atomic_write(
            self.mappings_path,
            json.dumps(mappings, sort_keys=True).encode("utf-8"),
            private=True,
        )

    def resolve_dataset(self, dataset):
        validate_dataset_name(dataset)
        mapping = self._mappings().get(dataset)
        if mapping is None:
            return dataset, [dataset]
        if not isinstance(mapping, dict):
            raise FairsealError("local dataset metadata is invalid")
        table = mapping.get("table")
        tables = mapping.get("tables") or [table]
        if not isinstance(table, str) or not isinstance(tables, list) or not tables:
            raise FairsealError("local dataset metadata is invalid")
        for name in [table] + tables:
            validate_dataset_name(name)
        return table, tables

    @property
    def trusted_keys_path(self):
        return self.home / "trusted_keys.json"

    def trusted_keys(self):
        """Fingerprints this user confirmed in person, keyed by FAIRDatabase user id.

        Kept only on this computer, because the server cannot be trusted to say
        which lock belongs to whom (like ssh's known_hosts file).
        """
        try:
            value = json.loads(self.trusted_keys_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise FairsealError("local trusted key list is invalid") from exc
        if not isinstance(value, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()
        ):
            raise FairsealError("local trusted key list is invalid")
        return value

    def trust_key(self, user_id, key_fingerprint):
        if not isinstance(user_id, str) or not user_id:
            raise FairsealError("recipient has no user id")
        trusted = self.trusted_keys()
        trusted[user_id] = key_fingerprint
        atomic_write(
            self.trusted_keys_path,
            json.dumps(trusted, sort_keys=True).encode("utf-8"),
            private=True,
        )

    @property
    def seen_versions_path(self):
        return self.home / "seen_versions.json"

    def seen_versions(self):
        """Newest file version this computer has opened or made, per dataset table.

        Kept only on this computer (not a cookie: the server never sees or sets
        it). Lets fairseal refuse an older genuine copy the server hands out after
        a newer one was already seen here.
        """
        try:
            value = json.loads(self.seen_versions_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise FairsealError("local seen-versions list is invalid") from exc
        if not isinstance(value, dict) or any(
            not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int)
            for k, v in value.items()
        ):
            raise FairsealError("local seen-versions list is invalid")
        return value

    def remember_version(self, table, key_version):
        """Record `key_version` for `table` if it is newer than what is recorded."""
        validate_dataset_name(table)
        key_version = int(key_version)
        seen = self.seen_versions()
        if seen.get(table, 0) >= key_version:
            return
        seen[table] = key_version
        atomic_write(
            self.seen_versions_path,
            json.dumps(seen, sort_keys=True).encode("utf-8"),
            private=True,
        )

    def plain_path(self, dataset):
        validate_dataset_name(dataset)
        return self.home / "plain" / (dataset + ".csv")

    def identity_exists(self):
        return self.identity_path.exists()

    def save_identity(self, protected):
        atomic_write(self.identity_path, bytes(protected), private=True)

    def load_identity(self, password):
        try:
            protected = self.identity_path.read_bytes()
        except FileNotFoundError as exc:
            raise FairsealError("no local identity; run fairseal init first") from exc
        return unprotect_private_key(protected, password)

    def save_plain(self, dataset, frame):
        path = self.plain_path(dataset)
        atomic_write(path, csv_bytes(frame), private=True)
        return path

    def load_plain(self, dataset):
        path = self.plain_path(dataset)
        try:
            return read_csv(path.read_bytes(), allow_row_tag=True)
        except FileNotFoundError as exc:
            raise FairsealError(
                "plain part is not cached; provide --plain or use the core export"
            ) from exc

    def write_output(self, path, frame, overwrite=False):
        path = Path(path)
        if path.exists() and not overwrite:
            raise FairsealError("output file already exists; use --force")
        atomic_write(path, csv_bytes(frame), private=True)
        return path

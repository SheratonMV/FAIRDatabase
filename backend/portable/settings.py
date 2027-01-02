"""Where a portable install keeps its data, and its settings file ``portable.env``.

The data folder is outside the code folder, so replacing the code (a new zip,
``git pull``) never touches the database or uploaded files:

* Windows: ``%LOCALAPPDATA%\\FAIRDatabase``
* macOS:   ``~/Library/Application Support/FAIRDatabase``
* Linux:   ``~/.local/share/FAIRDatabase``

``--data-dir`` or ``FAIRDB_DATA_DIR`` picks another folder.
"""
import os
from pathlib import Path

ENV_NAME = "portable.env"

# Plugins needing torch stay off until `fairdb plugin enable <name>`.
TORCH_PLUGINS = ("horizontal_fl", "vertical_fl")


def default_data_dir() -> Path:
    override = os.getenv("FAIRDB_DATA_DIR")
    if override:
        return Path(override).expanduser()
    from platformdirs import user_data_dir
    return Path(user_data_dir("FAIRDatabase", appauthor=False, roaming=False))


class Layout:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir).expanduser().resolve()
        self.env_file = self.root / ENV_NAME
        self.pg = self.root / "pg"
        self.storage = self.root / "storage"
        self.uploads = self.root / "uploads"
        self.logs = self.root / "logs"
        self.backups = self.root / "backups"

    def make_dirs(self):
        for d in (self.root, self.storage, self.uploads, self.logs, self.backups):
            d.mkdir(parents=True, exist_ok=True)
            _owner_only(d)


def _owner_only(path: Path):
    # Windows profile folders are already private to their user; elsewhere
    # make the folder unreadable to other accounts on the machine.
    if os.name != "nt":
        os.chmod(path, 0o700)


def read_env(path: Path) -> dict:
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def write_env(path: Path, values: dict):
    lines = ["# FAIRDatabase portable settings. Holds secrets: do not share or commit."]
    lines += [f"{k}={v}" for k, v in values.items()]
    tmp = path.with_suffix(".tmp")
    # Create the file private from the first byte, then move it into place.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)

"""Start, stop and set up the private Postgres server used in portable mode.

The Postgres programs come from the ``pgserver`` wheel (``pginstall/bin``), so
nothing is installed system-wide. The server only listens on 127.0.0.1, has no
Unix socket (so no other local account can reach it through the file system),
and every connection needs the random password written at ``init``
(password check: scram-sha-256).
"""
import os
import secrets
import socket
import subprocess
import tempfile
from pathlib import Path

EXE = ".exe" if os.name == "nt" else ""


def bin_dir() -> Path:
    """Folder holding initdb / pg_ctl / pg_dump. ``FAIRDB_PG_BIN`` overrides it."""
    override = os.getenv("FAIRDB_PG_BIN")
    if override:
        return Path(override)
    try:
        import pgserver  # noqa: WPS433 (imported only to find its files)
    except ImportError as exc:
        raise RuntimeError(
            "Portable Postgres is missing. Run `uv sync` in the FAIRDatabase folder."
        ) from exc
    return Path(pgserver.__file__).resolve().parent / "pginstall" / "bin"


def tool(name: str) -> str:
    path = bin_dir() / f"{name}{EXE}"
    if not path.exists():
        raise RuntimeError(f"Postgres program not found: {path}")
    return str(path)


def free_port() -> int:
    """Ask the operating system for a port nobody is using right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(args, **kw):
    """Run a Postgres program and raise with its error text on failure.

    Output goes to temporary files, not pipes: ``pg_ctl start`` leaves the
    server running with the pipe handles inherited, and reading a pipe would
    then wait forever (seen on Windows; pgserver works around it the same way).
    """
    with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
        try:
            subprocess.run(args, check=True, stdout=out, stderr=err,
                           stdin=subprocess.DEVNULL, text=True, **kw)
        except subprocess.CalledProcessError as exc:
            err.seek(0)
            out.seek(0)
            text = (err.read() or out.read()).strip()
            # CalledProcessError's message leaves out what the program said,
            # which is the only part that explains the failure: put it in.
            raise RuntimeError(
                f"{Path(args[0]).stem} failed (exit {exc.returncode}): "
                f"{text or 'no error text'}"
            ) from exc


def _refuse_root():
    # Postgres will not run as root / Administrator: say so plainly instead of
    # failing deep inside initdb.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise RuntimeError("Run fairdb as your normal user account, not as root.")


HBA = """\
# Written by FAIRDatabase portable mode. Only this computer, only with the password.
# TYPE  DATABASE  USER  ADDRESS        METHOD
host    all       all   127.0.0.1/32   scram-sha-256
host    all       all   ::1/128        scram-sha-256
"""


def init_cluster(pg_dir: Path, user: str, password: str, port: int) -> None:
    """Create a new database cluster in ``pg_dir`` (must not exist yet)."""
    if pg_dir.exists() and any(pg_dir.iterdir()):
        raise RuntimeError(f"{pg_dir} already holds a database; refusing to overwrite it.")
    _refuse_root()
    pg_dir.mkdir(parents=True, exist_ok=True)
    # initdb reads the superuser password from a file, never from the command
    # line, so it does not show up in the process list.
    fd, pwfile = tempfile.mkstemp(prefix="fairdb-pw-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(password)
        _run([
            tool("initdb"), "-D", str(pg_dir), "-U", user,
            f"--pwfile={pwfile}", "--auth=scram-sha-256",
            "--encoding=UTF8", "--no-locale",
        ])
    finally:
        os.remove(pwfile)

    (pg_dir / "pg_hba.conf").write_text(HBA)
    with open(pg_dir / "postgresql.conf", "a", encoding="utf-8") as fh:
        fh.write(
            "\n# FAIRDatabase portable mode\n"
            "listen_addresses = '127.0.0.1'\n"
            f"port = {port}\n"
            "unix_socket_directories = ''\n"
            "password_encryption = 'scram-sha-256'\n"
        )


def set_port(pg_dir: Path, port: int) -> None:
    """Rewrite the port line (used when the stored port is taken by another program)."""
    conf = pg_dir / "postgresql.conf"
    lines = conf.read_text(encoding="utf-8").splitlines()
    out = [f"port = {port}" if ln.startswith("port = ") else ln for ln in lines]
    conf.write_text("\n".join(out) + "\n", encoding="utf-8")


def is_running(pg_dir: Path) -> bool:
    res = subprocess.run([tool("pg_ctl"), "-D", str(pg_dir), "status"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL)
    return res.returncode == 0


def start(pg_dir: Path, log_file: Path) -> None:
    if is_running(pg_dir):
        return
    _refuse_root()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        _run([tool("pg_ctl"), "-D", str(pg_dir), "-l", str(log_file), "-w", "-t", "60", "start"])
    except RuntimeError as exc:
        tail = ""
        if log_file.exists():
            tail = "\n".join(log_file.read_text(errors="replace").splitlines()[-15:])
        raise RuntimeError(f"Postgres did not start.\n{exc}\n{tail}") from exc


def stop(pg_dir: Path) -> None:
    if is_running(pg_dir):
        _run([tool("pg_ctl"), "-D", str(pg_dir), "-w", "-m", "fast", "stop"])


def dump(out_file: Path, host: str, port: int, user: str, password: str, db: str) -> None:
    env = {**os.environ, "PGPASSWORD": password}
    _run([tool("pg_dump"), "-h", host, "-p", str(port), "-U", user, "-d", db,
          "-Fc", "-f", str(out_file)], env=env)


def new_password() -> str:
    return secrets.token_urlsafe(32)



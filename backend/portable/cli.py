"""``fairdb``: set up and run FAIRDatabase on one computer, without Docker or admin rights.

    uv run fairdb init                 # new data folder, database, first admin
    uv run fairdb start [--open]       # http://127.0.0.1:5000 (this computer only)
    uv run fairdb status | stop | backup
    uv run fairdb plugin enable horizontal_fl

Settings and secrets live in ``<data folder>/portable.env`` (see ``settings.py``),
never in ``backend/.env``, so a Docker install in the same checkout is not affected.
"""
import argparse
import getpass
import os
import shutil
import socket
import subprocess
import sys
import webbrowser
from datetime import datetime
from pathlib import Path

from portable import pg
from portable.settings import TORCH_PLUGINS, Layout, default_data_dir, read_env, write_env

BACKEND_DIR = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"   # local only; there is deliberately no option to change it
DEFAULT_APP_PORT = 5000


def _say(msg):
    print(f"[fairdb] {msg}", flush=True)


def _fail(msg, code=1):
    print(f"[fairdb] error: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def _port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, port))
        except OSError:
            return False
    return True


def _load(layout):
    if not layout.env_file.exists():
        _fail(f"No portable install in {layout.root}. Run `uv run fairdb init` first.")
    return read_env(layout.env_file)


def _export(env):
    """Put the settings into this process's environment *before* the Flask
    app is imported: ``config.py`` reads them at import time."""
    os.environ.update(env)
    for p in (str(BACKEND_DIR), str(BACKEND_DIR.parent)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _ensure_db_running(layout, env):
    if pg.is_running(layout.pg):
        return env
    port = int(env["POSTGRES_PORT"])
    if not _port_free(port):
        # Another program took the port since last time: move to a free one.
        port = pg.free_port()
        pg.set_port(layout.pg, port)
        env["POSTGRES_PORT"] = str(port)
        write_env(layout.env_file, env)
        _say(f"database port changed to {port}")
    pg.start(layout.pg, layout.logs / "postgres.log")
    return env


def _make_app():
    from app import create_app
    from config import load_settings
    app = create_app()
    load_settings(app)
    return app


# ── commands ─────────────────────────────────────────────────────────────────

def cmd_init(args, layout):
    if layout.env_file.exists():
        _fail(f"{layout.root} is already set up. Use `fairdb start`.")
    if layout.pg.exists() and any(layout.pg.iterdir()):
        _fail(f"{layout.pg} already holds a database but no {layout.env_file.name}; "
              "move it away or pick another --data-dir.")

    email = (os.getenv("FAIRDB_ADMIN_EMAIL") or "").strip()
    password = os.getenv("FAIRDB_ADMIN_PASSWORD") or ""
    if not email:
        email = input("Admin email: ").strip()
    if not password:
        password = getpass.getpass("Admin password (at least 12 characters): ")
        if getpass.getpass("Repeat password: ") != password:
            _fail("passwords differ")

    # Check the password rules before creating anything, so a typo does not
    # leave a half-made install behind. (Not via src.auth.backends: importing
    # config now would freeze its settings before portable.env exists.)
    from src.auth.password_policy import WeakPassword, check_password_policy
    if "@" not in email:
        _fail("please enter a valid email address")
    try:
        check_password_policy(email, password)
    except WeakPassword as exc:
        _fail(str(exc))

    layout.make_dirs()
    db_password = pg.new_password()
    db_port = pg.free_port()
    import secrets
    env = {
        "FAIRDB_MODE": "portable",
        "ENV": "production",
        "SECRET_KEY": secrets.token_urlsafe(48),
        "POSTGRES_HOST": HOST,
        "POSTGRES_PORT": str(db_port),
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": db_password,
        "POSTGRES_DB_NAME": "postgres",
        "FAIRDB_STORAGE_DIR": str(layout.storage),
        "UPLOAD_FOLDER": str(layout.uploads),
        "FAIRDB_APP_PORT": str(DEFAULT_APP_PORT),
        "FAIRDB_PLUGINS_DISABLED": ",".join(TORCH_PLUGINS),
    }
    _say(f"creating database in {layout.pg}")
    pg.init_cluster(layout.pg, env["POSTGRES_USER"], db_password, db_port)
    write_env(layout.env_file, env)
    pg.start(layout.pg, layout.logs / "postgres.log")
    try:
        _export(env)
        app = _make_app()   # applies the core, kernel and plugin schema
        with app.app_context():
            _create_admin(app, email, password)
    finally:
        pg.stop(layout.pg)
    _say(f"ready. Data folder: {layout.root}")
    _say("start with: uv run fairdb start")


def _create_admin(app, email, password):
    import psycopg2
    from src.auth.backends import LocalAuth, normalise_email
    conn = psycopg2.connect(
        host=app.config["POSTGRES_HOST"], port=app.config["POSTGRES_PORT"],
        user=app.config["POSTGRES_USER"], password=app.config["POSTGRES_PASSWORD"],
        dbname=app.config["POSTGRES_DB_NAME"],
    )
    try:
        user_id = LocalAuth(conn).create_user(email, password)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO _fd.user_roles (user_id, role, assigned_by) VALUES (%s, 'admin', %s) "
                "ON CONFLICT (user_id) DO UPDATE SET role = 'admin', assigned_at = now()",
                (user_id, user_id),
            )
            cur.execute(
                "INSERT INTO _fd.role_audit (user_id, old_role, new_role, changed_by) "
                "VALUES (%s, NULL, 'admin', %s)",
                (user_id, user_id),
            )
        conn.commit()
    finally:
        conn.close()
    _say(f"admin account: {normalise_email(email)}")


def cmd_start(args, layout):
    env = _load(layout)
    app_port = int(args.port or env.get("FAIRDB_APP_PORT", DEFAULT_APP_PORT))
    if not _port_free(app_port):
        _fail(f"port {app_port} is in use; pass --port <number>")
    env = _ensure_db_running(layout, env)
    url = f"http://{HOST}:{app_port}"
    # Links to stored files are built from this, never from the request's Host header.
    env["FAIRDB_PUBLIC_URL"] = url
    env["IMAGEHUB_PUBLIC_STORAGE_URL"] = url
    _export(env)
    _stop_on_signals()
    try:
        app = _make_app()
        from waitress import serve
        _say(f"running at {url}  (Ctrl+C to stop)")
        if args.open:
            webbrowser.open(url)
        # Several threads, so a plugin calling another plugin's route over
        # HTTP (e.g. horizontal_fl -> /model/parameter-sets) does not wait on itself.
        serve(app, host=HOST, port=app_port, threads=8, ident="FAIRDatabase")
    except KeyboardInterrupt:
        pass
    finally:
        if not args.keep_db:
            pg.stop(layout.pg)
            _say("database stopped")


def _stop_on_signals():
    """Treat "terminate" and "terminal closed" like Ctrl+C, so the database
    is shut down cleanly instead of being left running."""
    import signal

    def _interrupt(signum, frame):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)


def cmd_stop(args, layout):
    _load(layout)
    pg.stop(layout.pg)
    _say("database stopped")


def cmd_status(args, layout):
    env = _load(layout)
    _say(f"data folder:   {layout.root}")
    _say(f"database:      {'running' if pg.is_running(layout.pg) else 'stopped'} "
         f"(port {env.get('POSTGRES_PORT')})")
    _say(f"app port:      {env.get('FAIRDB_APP_PORT', DEFAULT_APP_PORT)}")
    _say(f"plugins off:   {env.get('FAIRDB_PLUGINS_DISABLED') or '(none)'}")


def cmd_backup(args, layout):
    env = _load(layout)
    was_running = pg.is_running(layout.pg)
    env = _ensure_db_running(layout, env)
    target = layout.backups / datetime.now().strftime("%Y%m%d-%H%M%S")
    target.mkdir(parents=True, mode=0o700)
    try:
        pg.dump(target / "database.dump", HOST, int(env["POSTGRES_PORT"]),
                env["POSTGRES_USER"], env["POSTGRES_PASSWORD"], env["POSTGRES_DB_NAME"])
    finally:
        if not was_running:
            pg.stop(layout.pg)
    shutil.copytree(layout.storage, target / "storage")
    shutil.copytree(layout.uploads, target / "uploads")
    _say(f"backup written to {target}")
    _say("it holds all data in readable form: keep it as safe as the data folder")


def cmd_plugin(args, layout):
    env = _load(layout)
    disabled = [p for p in env.get("FAIRDB_PLUGINS_DISABLED", "").split(",") if p]
    name = args.name
    import re
    if not re.fullmatch(r"[a-z0-9_]+", name) or not (BACKEND_DIR / "plugins" / name / "plugin.py").exists():
        _fail(f"no plugin called {name!r}")
    if args.action == "enable":
        if name in TORCH_PLUGINS and not _torch_installed():
            uv = shutil.which("uv")
            if not uv:
                _fail("this plugin needs torch: run `uv sync --extra fl` and try again")
            _say("installing torch (large download) ...")
            subprocess.run([uv, "sync", "--inexact", "--extra", "fl"],
                           cwd=BACKEND_DIR.parent, check=True)
        disabled = [p for p in disabled if p != name]
    else:
        if name not in disabled:
            disabled.append(name)
    env["FAIRDB_PLUGINS_DISABLED"] = ",".join(disabled)
    write_env(layout.env_file, env)
    _say(f"{name} {args.action}d; restart `fairdb start` to apply")


def _torch_installed():
    import importlib.util
    return importlib.util.find_spec("torch") is not None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fairdb", description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", help="data folder (default: per-user app data folder)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the data folder, database and first admin")
    p = sub.add_parser("start", help="run the app on this computer")
    p.add_argument("--port", type=int, help=f"app port (default {DEFAULT_APP_PORT})")
    p.add_argument("--open", action="store_true", help="open the browser")
    p.add_argument("--keep-db", action="store_true", help="leave the database running on exit")
    sub.add_parser("stop", help="stop the database if it was left running")
    sub.add_parser("status", help="show where the data is and what is running")
    sub.add_parser("backup", help="copy database and files into <data>/backups")
    p = sub.add_parser("plugin", help="switch a plugin on or off")
    p.add_argument("action", choices=["enable", "disable"])
    p.add_argument("name")
    args = parser.parse_args(argv)

    layout = Layout(Path(args.data_dir) if args.data_dir else default_data_dir())
    commands = {"init": cmd_init, "start": cmd_start, "stop": cmd_stop,
                "status": cmd_status, "backup": cmd_backup, "plugin": cmd_plugin}
    try:
        commands[args.cmd](args, layout)
    except RuntimeError as exc:
        _fail(str(exc))
    except subprocess.CalledProcessError as exc:
        _fail(f"{Path(exc.cmd[0]).name} failed: {(exc.stderr or '').strip()}")


if __name__ == "__main__":
    main()

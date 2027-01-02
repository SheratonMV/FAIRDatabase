"""Portable mode: run FAIRDatabase on one computer without Docker or admin rights.

Postgres comes from the ``pgserver`` wheel, login and file storage are handled
by Flask itself (``src/auth/backends.py``, ``kernel/storage_local.py``).
Entry point: ``uv run fairdb ...`` (see ``portable/cli.py``).
"""

"""Entry point for ``uv run fairdb``.

The app's modules (``config``, ``app``, ``src``, ``kernel``, ``plugins``) live in
``backend/`` and import each other by those short names, so this shim puts
``backend/`` and the repository root (for ``AnonyBiome`` and ``PBKFAIRModel``)
on the import path, the same as ``backend/run.sh`` does with PYTHONPATH, then
hands over to ``backend/portable/cli.py``.
"""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def main():
    for p in (_ROOT / "backend", _ROOT):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    from portable.cli import main as cli_main
    cli_main()

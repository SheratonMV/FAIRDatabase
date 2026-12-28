"""Real-database fixtures from ``tests/realdb/conftest.py`` (not a parent of this
folder). Every test here is skipped unless run through
``backend/tests/realdb/run_tempdb_tests.sh``, which starts a throwaway Postgres."""
from tests.realdb.conftest import *  # noqa: F401,F403

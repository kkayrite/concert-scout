"""Isolated, throwaway test environment.

Guarantees:

- tests never touch the live database, logs or user files;
- every run gets its own fresh, writable temporary root (``--basetemp``
  equivalent set explicitly), so the tests depend on neither the global
  ``TEMP`` state nor the order in which tests run, and never touch the
  possibly unwritable default ``<system temp>/pytest-of-<user>`` directory;
- the application engine is built from ``DATABASE_URL`` at import time, so the
  test database is fixed *before* any ``app`` module is imported, and the full
  schema is applied once per session (durable provider/queue state needs it);
- the whole root is removed when the session ends.

No global ``tempfile`` state is mutated: the basetemp is handed to pytest
through ``config.option.basetemp`` (the same code path as the ``--basetemp``
flag), and the throwaway root is created with ``tempfile.mkdtemp(dir=...)``.
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

# Make ``app`` importable no matter how pytest was launched (bare ``pytest``
# does not put the backend directory on sys.path by itself).
_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _throwaway_root() -> Path:
    """A fresh writable directory for this run, created with an explicit dir.

    ``dir`` is taken from the OS temp variables directly (never via
    ``tempfile.gettempdir()``), so a broken default ``pytest-of-<user>``
    location cannot affect us. The system temp directory itself is writable;
    only pytest's nested default is not, and we do not use it.
    """
    system_temp = (os.environ.get('TMPDIR') or os.environ.get('TEMP')
                   or os.environ.get('TMP'))
    return Path(tempfile.mkdtemp(prefix='concert-scout-tests-', dir=system_temp))


_ROOT = _throwaway_root()


def pytest_configure(config):
    """Explicit per-run basetemp — the ``--basetemp`` code path, set in code.

    pytest then uses this directory verbatim (rm + recreate) instead of
    resolving ``<temp>/pytest-of-<user>/pytest-N``, which removes any
    dependence on global temp state, on a writable nested default, or on test
    ordering. Set here in the conftest so it is in place before pytest builds
    its ``TempPathFactory`` from ``config.option.basetemp``.
    """
    if config.option.basetemp is None:
        config.option.basetemp = _ROOT / 'pytest-tmp'


# Database isolation: the live DB must never be reachable from tests. The app
# engine reads DATABASE_URL at import time, hence this ordering.
os.environ['DATABASE_URL'] = 'sqlite:///' + (_ROOT / 'test.db').as_posix()

from app.database import Base, engine  # noqa: E402
import app.models  # noqa: E402,F401  (register legacy tables)
import app.research_models  # noqa: E402,F401  (register durable queue/provider tables)

# Apply the complete schema once: provider state, jobs, backlog, provenance
# and settings all live in SQLite and must exist for every test.
Base.metadata.create_all(bind=engine)


@pytest.fixture(scope='session', autouse=True)
def _remove_throwaway_root():
    yield
    engine.dispose()
    shutil.rmtree(_ROOT, ignore_errors=True)

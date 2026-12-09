"""Run tests against a throwaway SQLite database, never the live one."""
import os
import tempfile
from pathlib import Path

_ROOT = Path(tempfile.mkdtemp(prefix='concert-scout-tests-'))
os.environ['DATABASE_URL'] = 'sqlite:///' + (_ROOT / 'test.db').as_posix()

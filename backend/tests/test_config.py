"""Configuration loading: .env discovery, precedence, validation, cwd-independence.

The integration checks run ``app.config`` in a fresh subprocess so the import
time side effects are isolated and cannot leak into other tests.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import config

_BACKEND = Path(config.__file__).resolve().parents[1]


def test_resolve_database_url_is_cwd_independent():
    # A relative sqlite path resolves against the project root (BASE_DIR),
    # never the current working directory.
    resolved = config._resolve_database_url('sqlite:///./concert_scout.db')
    assert resolved == 'sqlite:///' + (config.BASE_DIR / 'concert_scout.db').as_posix()
    # An absolute path and :memory: are preserved.
    assert config._resolve_database_url('sqlite:///:memory:') == 'sqlite:///:memory:'
    absolute = 'sqlite:///C:/data/scout.db'
    assert config._resolve_database_url(absolute) == absolute
    # Non-sqlite URLs pass through untouched.
    assert config._resolve_database_url('postgresql://x/y') == 'postgresql://x/y'


def test_env_int_and_float_validation(monkeypatch):
    monkeypatch.setenv('CS_TEST_INT', 'abc')
    with pytest.raises(ValueError, match='целым числом'):
        config._env_int('CS_TEST_INT', 5)
    # Below the minimum is rejected with a clear message.
    monkeypatch.setenv('CS_TEST_INT', '0')
    with pytest.raises(ValueError, match='меньше 1'):
        config._env_int('CS_TEST_INT', 5, minimum=1)
    # A valid value parses; an empty/absent value falls back to the default.
    monkeypatch.setenv('CS_TEST_INT', '42')
    assert config._env_int('CS_TEST_INT', 5, minimum=1) == 42
    monkeypatch.delenv('CS_TEST_INT', raising=False)
    assert config._env_int('CS_TEST_INT', 7) == 7
    monkeypatch.setenv('CS_TEST_FLOAT', 'not-a-number')
    with pytest.raises(ValueError, match='числом'):
        config._env_float('CS_TEST_FLOAT', 0.5)


def _run_config_subprocess(tmp_path, env_overrides, code):
    env = dict(os.environ)
    env['PYTHONPATH'] = str(_BACKEND)
    for key in list(env):
        if key.startswith('CS_TEST_') or key in env_overrides:
            env.pop(key, None)
    env.update(env_overrides)
    # Run from an unrelated cwd to prove config discovery is cwd-independent.
    return subprocess.run([sys.executable, '-c', code], env=env, cwd=str(tmp_path),
                          capture_output=True, text=True)


def test_env_file_is_loaded_and_process_env_wins(tmp_path):
    env_file = tmp_path / 'custom.env'
    env_file.write_text(
        'CODEX_QUOTA_COOLDOWN=120\nMAX_RESEARCH_ITEMS=7\n', encoding='utf-8')
    code = ('from app import config; '
            'print(config.CODEX_QUOTA_COOLDOWN); '
            'print(config.MAX_RESEARCH_ITEMS)')
    result = _run_config_subprocess(
        tmp_path,
        {'CONCERT_SCOUT_ENV_FILE': str(env_file),
         # Process environment must take priority over the .env value (7).
         'MAX_RESEARCH_ITEMS': '99'},
        code)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    # CODEX_QUOTA_COOLDOWN is absent from the environment, so the .env value applies.
    assert lines[0] == '120'
    # MAX_RESEARCH_ITEMS is set in the environment, so it wins over .env.
    assert lines[1] == '99'


def test_invalid_env_value_fails_clearly_without_leaking(tmp_path):
    env_file = tmp_path / 'bad.env'
    env_file.write_text('MAX_RESEARCH_ITEMS=abc\n', encoding='utf-8')
    result = _run_config_subprocess(
        tmp_path, {'CONCERT_SCOUT_ENV_FILE': str(env_file)},
        'from app import config')
    assert result.returncode != 0
    combined = result.stderr + result.stdout
    assert 'MAX_RESEARCH_ITEMS' in combined
    assert 'целым числом' in combined
    # The raw invalid text must never be echoed (no secrets/values in logs).
    assert 'abc' not in combined


def test_defaults_are_safe_and_settings_flow(tmp_path):
    # With no .env and no overrides, safe defaults apply and the queue/batch
    # settings the router and settings_service rely on are present and positive.
    env_file = tmp_path / 'empty.env'
    env_file.write_text('', encoding='utf-8')
    code = ('from app import config; '
            'print(config.RESEARCH_PROVIDER); '
            'print(config.MAX_RESEARCH_ITEMS >= 1); '
            'print(config.MAX_PARALLEL_JOBS >= 1); '
            'print(config.MAX_JOB_ATTEMPTS >= 1); '
            'print(config.RETRY_MAX_SECONDS >= config.RETRY_BASE_SECONDS)')
    result = _run_config_subprocess(
        tmp_path, {'CONCERT_SCOUT_ENV_FILE': str(env_file)}, code)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == 'auto'
    assert all(line == 'True' for line in lines[1:])

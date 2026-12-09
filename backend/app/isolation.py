"""Isolation for research CLIs.

Prompt instructions are not a security boundary. Each model call runs in a
fresh empty temporary directory with a hardened, officially supported
permission config; the project database, CRM, secrets, attachments, Git
history and source tree are not placed there. OpenCode additionally gets an
isolated config home so user-level MCP servers and broad permissions do not
reappear. Codex runs with ``--sandbox read-only``, ``--ignore-user-config`` and
``--ignore-rules``, so user MCP servers and exec rules are not loaded.
"""
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

SENSITIVE_READS = (
    '**/*.db', '**/*.db-*', '**/*.sqlite', '**/*.sqlite3',
    '**/.env', '**/.env.*', '**/*.pem', '**/*.key', '**/*.pfx',
    '**/.ssh/**', '**/secrets/**', '**/.git/**',
    '**/crm/**', '**/attachments/**',
)

# Keep only variables the CLIs need to start and authenticate. Arbitrary user
# secrets (API keys, tokens, CI variables) are not inherited.
_SAFE_ENV_KEYS = (
    'PATH', 'PATHEXT', 'SystemRoot', 'SYSTEMROOT', 'WINDIR', 'COMSPEC',
    'TEMP', 'TMP', 'APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'HOMEDRIVE',
    'HOMEPATH', 'HOME', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE',
    'PROCESSOR_IDENTIFIER', 'OS', 'LANG', 'LC_ALL', 'NO_COLOR',
    'CODEX_HOME',
)


def hardened_opencode_config() -> dict:
    permissions = [
        {'action': 'edit', 'resource': '*', 'effect': 'deny'},
        {'action': 'shell', 'resource': '*', 'effect': 'deny'},
        {'action': 'subagent', 'resource': '*', 'effect': 'deny'},
        {'action': 'question', 'resource': '*', 'effect': 'deny'},
        {'action': 'external_directory', 'resource': '*', 'effect': 'deny'},
        {'action': 'read', 'resource': '*', 'effect': 'allow'},
    ]
    permissions.extend(
        {'action': 'read', 'resource': pattern, 'effect': 'deny'}
        for pattern in SENSITIVE_READS)
    return {
        '$schema': 'https://opencode.ai/config.json',
        'share': 'disabled',
        'autoupdate': False,
        'agents': {'explore': {'permissions': permissions}},
    }


def minimal_env(workspace: Path | None = None, for_opencode: bool = False) -> dict:
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env['NO_COLOR'] = '1'
    if for_opencode:
        # Isolate user config (including MCP servers) but keep provider auth in
        # the normal data directory.
        config_home = (workspace or Path(tempfile.gettempdir())) / '.config'
        config_home.mkdir(parents=True, exist_ok=True)
        env['XDG_CONFIG_HOME'] = str(config_home)
    return env


@contextmanager
def isolated_workspace(kind: str = 'research', with_opencode_config: bool = False):
    directory = tempfile.mkdtemp(prefix=f'concert-scout-{kind}-')
    path = Path(directory)
    try:
        (path / '.config').mkdir(parents=True, exist_ok=True)
        if with_opencode_config:
            import json
            (path / 'opencode.json').write_text(
                json.dumps(hardened_opencode_config(), ensure_ascii=False, indent=2),
                encoding='utf-8')
        yield path
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def isolation_manifest() -> dict:
    return {
        'workspace': 'свежий временный каталог на каждый вызов',
        'denied_reads': list(SENSITIVE_READS),
        'codex': ['--sandbox read-only', '--ignore-user-config', '--ignore-rules',
                  '--ephemeral', '--skip-git-repo-check'],
        'opencode': ['project opencode.json', 'agent explore',
                     'edit/shell/subagent/external_directory denied',
                     'isolated XDG_CONFIG_HOME'],
        'inherited_env': list(_SAFE_ENV_KEYS),
    }

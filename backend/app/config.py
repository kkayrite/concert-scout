"""Application configuration.

The ``.env`` file is loaded from the project root (never from the current
working directory), so the application behaves identically no matter where
it is started from. Process environment variables win over file values.
Every value is validated at startup; errors name the offending variable and
say what is expected. Numeric settings are never logged with their raw text,
and no secret-like value is ever printed by this module.
"""
from pathlib import Path
import os

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[2]

# Predictable config lookup: <project root>/.env. CONCERT_SCOUT_ENV_FILE can
# point at another file (test environments, alternative deployments).
ENV_FILE = Path(os.getenv("CONCERT_SCOUT_ENV_FILE") or (BASE_DIR / ".env"))
# load_dotenv never overwrites variables already present in the process
# environment, so real environment variables keep priority over .env values.
load_dotenv(ENV_FILE)


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            # The raw text is deliberately not repeated: a mistyped value
            # could be anything, and error messages end up in logs.
            raise ValueError(
                f"Переменная {name} должна быть целым числом"
            ) from None
    if minimum is not None and value < minimum:
        raise ValueError(f"Переменная {name} не может быть меньше {minimum}")
    return value


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(
            f"Переменная {name} должна быть числом"
        ) from None


def _env_list(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    return list(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))


def _resolve_database_url(url: str) -> str:
    """Make SQLite file paths independent of the current working directory."""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return url
    path = url[len(prefix):]
    if not path or path == ":memory:":
        return url
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = BASE_DIR / candidate
    return prefix + candidate.as_posix()


DATABASE_URL = _resolve_database_url(
    _env_str("DATABASE_URL") or "sqlite:///" + (BASE_DIR / "concert_scout.db").as_posix())
REQUEST_TIMEOUT = _env_float("REQUEST_TIMEOUT", 15)
# Явно настраиваемый сетевой профиль приложения (ADR-025): trust_env
# управляет чтением прокси/сертификатов из окружения и реестра Windows.
# Диагностика третьей приёмки: при trust_env=True маршрут сбрасывается
# (ConnectError WinError 10054), прямой запрос без этих настроек возвращает
# HTTP 200. Профиль по умолчанию — прямой; включение чтения настроек
# окружения и явный прокси — отдельное решение оператора
# (CONCERT_SCOUT_HTTP_TRUST_ENV / CONCERT_SCOUT_FETCH_PROXY). Системные
# сетевые настройки не изменяются; TLS-проверки и robots.txt не отключаются.
HTTP_TRUST_ENV = _env_str("CONCERT_SCOUT_HTTP_TRUST_ENV", "false").lower() in ("1", "true", "yes")
FETCH_PROXY = _env_str("CONCERT_SCOUT_FETCH_PROXY") or None
FETCH_TIMEOUT = _env_float("CONCERT_SCOUT_FETCH_TIMEOUT", REQUEST_TIMEOUT)
USER_AGENT = _env_str("USER_AGENT", "ConcertScout/0.1 (local research tool)")

# Origins allowed to call the API directly. The Vite dev server proxies /api
# and needs no CORS entry; this list covers direct access and other frontends.
CORS_ORIGINS = _env_list(
    "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")

# Research model provider. "auto" uses Codex CLI first and switches to the free
# OpenCode models when Codex is missing or its plan limit is exhausted.
RESEARCH_PROVIDER = (_env_str("RESEARCH_PROVIDER") or "auto").lower()
if RESEARCH_PROVIDER not in ("auto", "codex", "opencode"):
    raise ValueError(
        "RESEARCH_PROVIDER должен быть одним из auto, codex, opencode")

CODEX_BIN = _env_str("CODEX_BIN")
CODEX_MODEL = _env_str("CODEX_MODEL")
CODEX_TIMEOUT = _env_int("CODEX_TIMEOUT", 180, minimum=1)
# How long Codex stays disabled after a usage-limit or missing-CLI error.
CODEX_QUOTA_COOLDOWN = _env_int("CODEX_QUOTA_COOLDOWN", 3600, minimum=1)

OPENCODE_BIN = _env_str("OPENCODE_BIN")
OPENCODE_MODEL = _env_str(
    "OPENCODE_MODEL", "opencode/deepseek-v4.1-flash-free")
OPENCODE_FALLBACK_MODELS = _env_list(
    "OPENCODE_FALLBACK_MODELS",
    "opencode/nemotron-3.5-lightning-free,opencode/flint-v1.1-free",
)
OPENCODE_MODELS = list(dict.fromkeys([OPENCODE_MODEL, *OPENCODE_FALLBACK_MODELS]))
# Free model with image input. Leave empty to disable image analysis on fallback.
OPENCODE_VISION_MODEL = _env_str(
    "OPENCODE_VISION_MODEL", "opencode/nemotron-3.5-super-vl-free")
OPENCODE_AGENT = _env_str("OPENCODE_AGENT", "explore")
OPENCODE_TIMEOUT = _env_int("OPENCODE_TIMEOUT", 300, minimum=1)

# Batch size of one research run: MAX_RESEARCH_ITEMS limits how many items are
# processed at once, NOT how many may be discovered. Overflow is queued.
MAX_RESEARCH_ITEMS = _env_int("MAX_RESEARCH_ITEMS", 10, minimum=1)

# Durable queue and retry policy. A job that meets an exhausted provider is
# parked in SQLite and resumed later instead of failing or looping.
MAX_PARALLEL_JOBS = _env_int("MAX_PARALLEL_JOBS", 1, minimum=1)
MAX_JOB_ATTEMPTS = _env_int("MAX_JOB_ATTEMPTS", 6, minimum=1)
RETRY_BASE_SECONDS = _env_int("RETRY_BASE_SECONDS", 60, minimum=1)
RETRY_MAX_SECONDS = max(RETRY_BASE_SECONDS,
                        _env_int("RETRY_MAX_SECONDS", 3600, minimum=1))
RETRY_JITTER = min(1.0, max(0.0, _env_float("RETRY_JITTER", 0.2)))
SCHEDULER_INTERVAL = _env_int("SCHEDULER_INTERVAL", 15, minimum=1)

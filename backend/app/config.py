from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parents[2]
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'concert_scout.db'}")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "15"))
USER_AGENT = os.getenv("USER_AGENT", "ConcertScout/0.1 (local research tool)")


def _env_list(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    return list(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))


# Research model provider. "auto" uses Codex CLI first and switches to the free
# OpenCode models when Codex is missing or its plan limit is exhausted.
RESEARCH_PROVIDER = os.getenv("RESEARCH_PROVIDER", "auto").strip().lower()
if RESEARCH_PROVIDER not in ("auto", "codex", "opencode"):
    RESEARCH_PROVIDER = "auto"

CODEX_BIN = os.getenv("CODEX_BIN", "").strip()
CODEX_MODEL = os.getenv("CODEX_MODEL", "").strip()
CODEX_TIMEOUT = int(os.getenv("CODEX_TIMEOUT", "180"))
# How long Codex stays disabled after a usage-limit or missing-CLI error.
CODEX_QUOTA_COOLDOWN = int(os.getenv("CODEX_QUOTA_COOLDOWN", "3600"))

OPENCODE_BIN = os.getenv("OPENCODE_BIN", "").strip()
OPENCODE_MODEL = os.getenv("OPENCODE_MODEL", "opencode/deepseek-v4.1-flash-free").strip()
OPENCODE_FALLBACK_MODELS = _env_list(
    "OPENCODE_FALLBACK_MODELS",
    "opencode/nemotron-3.5-lightning-free,opencode/flint-v1.1-free",
)
OPENCODE_MODELS = list(dict.fromkeys([OPENCODE_MODEL, *OPENCODE_FALLBACK_MODELS]))
# Free model with image input. Leave empty to disable image analysis on fallback.
OPENCODE_VISION_MODEL = os.getenv("OPENCODE_VISION_MODEL", "opencode/nemotron-3.5-super-vl-free").strip()
OPENCODE_AGENT = os.getenv("OPENCODE_AGENT", "explore").strip()
OPENCODE_TIMEOUT = int(os.getenv("OPENCODE_TIMEOUT", "300"))

# Hard cap on institutions returned by one research run, regardless of provider.
MAX_RESEARCH_ITEMS = max(1, int(os.getenv("MAX_RESEARCH_ITEMS", "10")))

# Durable queue and retry policy. A job that meets an exhausted provider is
# parked in SQLite and resumed later instead of failing or looping.
MAX_PARALLEL_JOBS = max(1, int(os.getenv("MAX_PARALLEL_JOBS", "1")))
MAX_JOB_ATTEMPTS = max(1, int(os.getenv("MAX_JOB_ATTEMPTS", "6")))
RETRY_BASE_SECONDS = max(1, int(os.getenv("RETRY_BASE_SECONDS", "60")))
RETRY_MAX_SECONDS = max(RETRY_BASE_SECONDS, int(os.getenv("RETRY_MAX_SECONDS", "3600")))
RETRY_JITTER = min(1.0, max(0.0, float(os.getenv("RETRY_JITTER", "0.2"))))
SCHEDULER_INTERVAL = max(1, int(os.getenv("SCHEDULER_INTERVAL", "15")))

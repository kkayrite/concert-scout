"""Errors that allow the research router to switch model providers.

A usage-limit answer means the same task can be retried with another endpoint.
Any other failure keeps the existing behaviour: the job fails after a bounded
number of attempts and the operator sees the error.
"""
import re


class ProviderUnavailable(RuntimeError):
    """The external model CLI cannot serve this request; another provider may."""


class ProviderNotInstalled(ProviderUnavailable):
    """The CLI executable was not found."""


class QuotaExceeded(ProviderUnavailable):
    """The plan, workspace or shared free limit stopped the request."""


class AllProvidersUnavailable(ProviderUnavailable):
    """Every enabled endpoint is unavailable.

    ``reason`` is ``quota`` when at least one endpoint was stopped by a limit,
    otherwise ``provider``. ``retry_after`` is the earliest moment the router
    may try again, in seconds.
    """

    def __init__(self, message: str, reason: str = 'provider',
                 retry_after: float | None = None):
        super().__init__(message)
        self.reason = reason
        self.retry_after = retry_after


# Exact wording and error codes observed in Codex and OpenCode CLIs.
_QUOTA_PATTERNS = (
    r"hit\s+your\s+usage\s+limit",
    r"usage[_ ]limit[_ ](?:exceeded|reached)",
    r"quota[_ ]exceeded",
    r"insufficient_quota",
    r"out\s+of\s+credits",
    r"credits?[_\s]+(?:have\s+been\s+|were\s+)?depleted",
    r"spend[_ ](?:cap|control|limit)",
    r"session[_ ]budget[_ ]exceeded",
    r"usage[_ ]not[_ ]included",
    r"rate[_ ]limit[_ ](?:exceeded|reached)",
    r"too\s+many\s+requests",
    r"free\s+usage\s+limit",
    r"free[-_ ]limit",
    r"http(?:[ _]status)?[ _:]*429",
    r"\b429\b",
)
_QUOTA_RE = re.compile("|".join(_QUOTA_PATTERNS), re.IGNORECASE)

_RETRY_AFTER_RES = (
    re.compile(r'"?retryAfterMs"?\s*[:=]\s*(\d+)', re.IGNORECASE),
    re.compile(r'retry[-_ ]?after["\']?\s*[:=]\s*"?(\d+(?:\.\d+)?)', re.IGNORECASE),
    re.compile(r'через\s+(\d+)\s*(?:сек|минут)', re.IGNORECASE),
)


def quota_snippet(*chunks: str, limit: int = 500) -> str | None:
    """Return a short excerpt around a quota/limit message, or None."""
    text = " \n".join(chunk for chunk in chunks if chunk)
    match = _QUOTA_RE.search(text)
    if not match:
        return None
    start = max(0, match.start() - 80)
    return text[start:match.start() + limit].strip()


def retry_after_seconds(*chunks: str) -> float | None:
    """Extract Retry-After from a provider message when it is present."""
    text = " \n".join(chunk for chunk in chunks if chunk)
    for index, pattern in enumerate(_RETRY_AFTER_RES):
        match = pattern.search(text)
        if not match:
            continue
        value = float(match.group(1))
        return value / 1000 if index == 0 else value
    return None


def is_shared_free_limit(*chunks: str) -> bool:
    """OpenCode reports one shared free-usage window for all free models."""
    text = " \n".join(chunk for chunk in chunks if chunk).lower()
    return any(marker in text for marker in (
        'free usage limit', 'free-limit', 'free limit', 'freeusagelimiterror',
    ))


def failure_reason(exc: Exception) -> str:
    if isinstance(exc, QuotaExceeded):
        return 'quota'
    if isinstance(exc, ProviderNotInstalled):
        return 'not_installed'
    if isinstance(exc, ProviderUnavailable):
        message = str(exc).lower()
        if 'json' in message or 'validate' in message or 'схем' in message:
            return 'invalid_output'
        return 'unavailable'
    if isinstance(exc, TimeoutError):
        return 'timeout'
    return 'error'

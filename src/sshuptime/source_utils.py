"""Shared mapping and bounded-output helpers for runtime adapters."""

import json
import re
from datetime import datetime
from typing import Any

REDACTED = "<redacted>"
SECRET_KEYS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "privatekey",
    "apikey",
    "accesskey",
    "authorization",
)
_SENSITIVE = (
    r"(?:password|passwd|secret|token|credential"
    r"|private[_-]?key|api[_-]?key|access[_-]?key)"
)
_VALUE = r"""(?:"[^"]*"|'[^']*'|\S+)"""
# Name lengths are capped so long log lines cannot cause quadratic matching.
_ASSIGNMENT = re.compile(rf"({_SENSITIVE}[\w.-]{{0,64}}=){_VALUE}", re.IGNORECASE)
_FLAG = re.compile(
    rf"(?<![\w-])(--?[\w-]{{0,64}}?{_SENSITIVE}[\w-]{{0,64}}\s{{1,8}})(?!-){_VALUE}",
    re.IGNORECASE,
)
_BARE_FLAG = re.compile(rf"--?[\w-]{{0,64}}?{_SENSITIVE}[\w-]{{0,64}}", re.IGNORECASE)
_AUTHORIZATION = re.compile(
    r"""(authorization["']?\s*[:=]\s*["']?)(?:(?:bearer|basic|token)\s+)?[^\s"']+""",
    re.IGNORECASE,
)
_URL_PASSWORD = re.compile(r"(://[^\s:/@]{0,256}:)[^\s@/]+@")


def redact_text(value: str) -> str:
    """Hide credentials written inline in commands, URLs, headers, or messages."""
    value = _AUTHORIZATION.sub(rf"\1{REDACTED}", value)
    value = _FLAG.sub(rf"\1{REDACTED}", value)
    value = _ASSIGNMENT.sub(rf"\1{REDACTED}", value)
    return _URL_PASSWORD.sub(rf"\1{REDACTED}@", value)


def redact_arguments(arguments: list[Any] | tuple[Any, ...]) -> list[Any]:
    """Hide a value that follows its secret flag as a separate argument."""
    result: list[Any] = []
    hide_next = False
    for argument in arguments:
        if not isinstance(argument, str):
            result.append(argument)
            hide_next = False
        elif hide_next and not argument.startswith("-"):
            result.append(REDACTED)
            hide_next = False
        else:
            result.append(redact_text(argument))
            hide_next = _BARE_FLAG.fullmatch(argument) is not None
    return result


def _safe_text(value: str) -> str:
    """Redact text, including JSON documents embedded in a string field."""
    if value.lstrip()[:1] in {"{", "["}:
        try:
            return json.dumps(safe_json(json.loads(value)))
        except ValueError, RecursionError:
            pass
    return redact_text(value)


def safe_json(value: Any, key: str = "") -> Any:
    """Make SDK objects JSON-safe and remove common credential fields."""
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if any(secret in normalized for secret in SECRET_KEYS) or normalized in {
        "env",
        "environment",
    }:
        return REDACTED
    if isinstance(value, dict):
        return {str(k): safe_json(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_json(v) for v in redact_arguments(value[:200])]
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def memory_text(value: float | None) -> str:
    """Format a byte count for compact inventory cells."""
    if value is None:
        return "—"
    return (
        f"{value / 1024**2:.0f} MiB"
        if value < 1024**3
        else f"{value / 1024**3:.1f} GiB"
    )


def log_tail(
    value: bytes | str | None, *, lines: int = 40, max_bytes: int = 32_768
) -> list[str]:
    """Keep a bounded tail of a runtime's log payload."""
    if not value:
        return []
    if isinstance(value, bytes):
        value = value[-max_bytes:].decode("utf-8", errors="replace")
    return value[-max_bytes:].splitlines()[-lines:]


def runtime_state(value: str | None) -> str:
    """Normalize engine-specific lifecycle names for the dashboard."""
    state = (value or "unknown").lower()
    return {
        "exited": "stopped",
        "dead": "crashed",
        "created": "stopped",
        "up": "running",
    }.get(state, state)


def docker_cpu(stats: dict) -> float:
    """Calculate Docker's CPU percentage from its current and prior samples."""
    current = stats.get("cpu_stats") or {}
    previous = stats.get("precpu_stats") or {}
    delta = (current.get("cpu_usage") or {}).get("total_usage", 0) - (
        previous.get("cpu_usage") or {}
    ).get("total_usage", 0)
    system_delta = current.get("system_cpu_usage", 0) - previous.get(
        "system_cpu_usage", 0
    )
    cores = (
        current.get("online_cpus")
        or len((current.get("cpu_usage") or {}).get("percpu_usage") or [])
        or 1
    )
    return max(0.0, delta / system_delta * cores * 100) if system_delta > 0 else 0.0

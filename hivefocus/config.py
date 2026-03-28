"""HiveFocus configuration.

Loads from environment variables or a .env file in the project root.
Real environment variables take precedence over .env values.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


def _find_env_file() -> Path | None:
    """Walk up from the project root looking for a .env file."""
    here = Path(__file__).resolve().parent.parent
    candidate = here / ".env"
    return candidate if candidate.exists() else None


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader — no third-party dependency required."""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _load_env() -> None:
    env_file = _find_env_file()
    if env_file:
        _load_dotenv(env_file)


def _parse_headers(raw: str) -> dict[str, str]:
    """Parse WEBHOOK_HEADERS_JSON into a dict.

    Accepts a JSON object string, e.g.::

        '{"Authorization": "Bearer token", "X-My-Key": "value"}'

    Returns an empty dict if the string is empty or unparseable.
    """
    raw = raw.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
        logger.warning("config: WEBHOOK_HEADERS_JSON is not a JSON object — ignoring")
    except json.JSONDecodeError as exc:
        logger.warning("config: could not parse WEBHOOK_HEADERS_JSON: %s", exc)
    return {}


@dataclass
class Config:
    # Required for sending: full webhook endpoint URL.
    # If empty, HiveFocus runs in monitor-only mode (logs but does not POST).
    webhook_url: str

    # HTTP headers to include on every POST (e.g. auth tokens).
    # Populated from WEBHOOK_HEADERS_JSON.
    webhook_headers: dict[str, str]

    poll_interval_seconds: float
    debounce_seconds: float
    retry_attempts: int
    retry_backoff_seconds: float

    # Optional: only sync Focus modes whose name appears in this list
    # (case-insensitive). Empty list = sync all Focus changes.
    quiet_focus_names: list[str] = field(default_factory=list)

    # Fallback Focus name when macOS does not report one (public API limitation).
    default_focus_name: str = "Focus"

    # Log level: DEBUG, INFO, WARNING, ERROR
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        _load_env()

        quiet_raw = os.environ.get("QUIET_FOCUS_NAMES", "").strip()
        quiet_names = [n.strip() for n in quiet_raw.split(",") if n.strip()] if quiet_raw else []

        return cls(
            webhook_url=os.environ.get("WEBHOOK_URL", "").rstrip("/"),
            webhook_headers=_parse_headers(os.environ.get("WEBHOOK_HEADERS_JSON", "")),
            poll_interval_seconds=float(os.environ.get("POLL_INTERVAL_SECONDS", "10")),
            debounce_seconds=float(os.environ.get("DEBOUNCE_SECONDS", "2")),
            retry_attempts=int(os.environ.get("RETRY_ATTEMPTS", "3")),
            retry_backoff_seconds=float(os.environ.get("RETRY_BACKOFF_SECONDS", "5")),
            quiet_focus_names=quiet_names,
            default_focus_name=os.environ.get("DEFAULT_FOCUS_NAME", "Focus"),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )

    @property
    def webhook_configured(self) -> bool:
        return bool(self.webhook_url)

    def validate(self) -> None:
        errors: list[str] = []
        if self.poll_interval_seconds < 1:
            errors.append("POLL_INTERVAL_SECONDS must be >= 1")
        if errors:
            raise ValueError("HiveFocus config errors:\n" + "\n".join(f"  - {e}" for e in errors))

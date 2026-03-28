"""Generic webhook client with exponential-backoff retry.

Sends POST requests to a configurable URL with configurable headers.
HiveFocus uses this to notify any HTTP endpoint when macOS Focus changes.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    success: bool
    status_code: int | None = None
    error: str | None = None
    attempts: int = 1
    response_body: dict | None = None


class WebhookClient:
    """POST a JSON payload to a webhook URL with retry.

    Args:
        url: Full endpoint URL, e.g. ``https://example.com/hooks/focus``.
        headers: Dict of HTTP headers to include on every request.
        retry_attempts: Max total attempts (1 = no retry).
        retry_backoff_seconds: Initial backoff; doubles each attempt, capped at 60 s.
        timeout_seconds: Per-request timeout.
    """

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        retry_attempts: int = 3,
        retry_backoff_seconds: float = 5.0,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._url = url
        self._retry_attempts = max(1, retry_attempts)
        self._retry_backoff = retry_backoff_seconds
        self._timeout = timeout_seconds
        self._session = requests.Session()
        if headers:
            self._session.headers.update(headers)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def send(self, payload: dict[str, Any]) -> SyncResult:
        """POST ``payload`` as JSON to the configured URL with retry.

        Returns a :class:`SyncResult` describing the outcome.
        """
        backoff = self._retry_backoff
        for attempt in range(1, self._retry_attempts + 1):
            try:
                resp = self._session.post(self._url, json=payload, timeout=self._timeout)
                if resp.status_code == 200:
                    try:
                        body = resp.json()
                    except Exception:
                        body = None
                    logger.info(
                        "webhook_client: POST OK | url=%s | attempt=%d",
                        self._url, attempt,
                    )
                    return SyncResult(
                        success=True,
                        status_code=resp.status_code,
                        attempts=attempt,
                        response_body=body,
                    )
                else:
                    logger.warning(
                        "webhook_client: POST HTTP %d | url=%s | attempt=%d/%d",
                        resp.status_code, self._url, attempt, self._retry_attempts,
                    )
                    if resp.status_code in (401, 403):
                        # Auth failure — no point retrying
                        return SyncResult(
                            success=False,
                            status_code=resp.status_code,
                            error=f"Auth rejected (HTTP {resp.status_code})",
                            attempts=attempt,
                        )

            except requests.exceptions.ConnectionError as exc:
                logger.warning(
                    "webhook_client: connection error | url=%s | attempt=%d/%d | %s",
                    self._url, attempt, self._retry_attempts, exc,
                )
            except requests.exceptions.Timeout:
                logger.warning(
                    "webhook_client: timed out | url=%s | attempt=%d/%d",
                    self._url, attempt, self._retry_attempts,
                )
            except Exception as exc:
                logger.error(
                    "webhook_client: unexpected error | url=%s | attempt=%d/%d | %s",
                    self._url, attempt, self._retry_attempts, exc,
                )

            if attempt < self._retry_attempts:
                logger.info("webhook_client: retrying in %.1fs…", backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

        return SyncResult(
            success=False,
            error=f"Failed after {self._retry_attempts} attempt(s)",
            attempts=self._retry_attempts,
        )

"""HiveFocus main watcher.

Orchestrates FocusDetector → state change detection → WebhookClient.

Responsibilities:
  - Track last known Focus state.
  - Debounce rapid successive changes (macOS sometimes fires multiple
    notifications in quick succession for one user action).
  - Detect meaningful state changes:
      * enabled changed (OFF→ON or ON→OFF)
      * focus_name changed while Focus remains ON (mode switch)
  - Filter by QUIET_FOCUS_NAMES if configured.
  - Skip duplicate sync calls (same enabled/name as last successful sync).
  - Log clearly: detected state, whether changed, sync result.

State change rules
------------------
A sync is considered necessary when:

  1. prev is None (first evaluation after startup) — always emit the baseline.
  2. enabled changed (ON↔OFF).
  3. Both prev and current are ON, but the effective focus_name changed.
     "Effective" means after applying default_focus_name for empty strings.

Rule 3 handles mode switches: Sleep → Do Not Disturb fires a new event even
though Focus remains enabled throughout.

Focus name tracking
-------------------
_last_raw_focus_name always holds the CURRENT effective mode name, updated
eagerly whenever a state with is_focused=True is received — before any change
gate or dedup logic.  This helps us consistently detect ON-state mode switches.

Startup baseline
----------------
The first evaluated state (prev is None) is always synced, whether Focus is
ON or OFF.  This allows webhook consumers to know the current state the moment
HiveFocus starts, without waiting for the next transition.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from hivefocus.config import Config
from hivefocus.focus_detector import FocusDetector, FocusState
from hivefocus.webhook_client import WebhookClient, SyncResult

logger = logging.getLogger(__name__)

SOURCE = "hivefocus"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class SyncPayload:
    enabled: bool
    focus_name: str

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SyncPayload):
            return False
        return self.enabled == other.enabled and self.focus_name == other.focus_name

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "focus_name": self.focus_name,
            "source": SOURCE,
            "timestamp": _utc_now_iso(),
        }


class FocusWatcher:
    """Connects FocusDetector to WebhookClient with debounce and dedup.

    Args:
        config: Loaded Config instance.
        client: WebhookClient (can be injected for testing).
    """

    def __init__(self, config: Config, client: Optional[WebhookClient] = None) -> None:
        self._config = config
        self._client = client or (
            WebhookClient(
                url=config.webhook_url,
                headers=config.webhook_headers,
                retry_attempts=config.retry_attempts,
                retry_backoff_seconds=config.retry_backoff_seconds,
            )
            if config.webhook_configured
            else None
        )
        self._detector = FocusDetector(
            on_change=self._on_focus_change,
            poll_interval_seconds=config.poll_interval_seconds,
            default_focus_name=config.default_focus_name,
        )

        # State tracking
        self._last_focus_state: Optional[FocusState] = None   # raw macOS state
        self._last_synced: Optional[SyncPayload] = None        # last successfully sent payload
        self._last_raw_focus_name: str = ""                    # effective name when Focus is ON

        # Debounce
        self._pending_state: Optional[FocusState] = None
        self._debounce_timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def start(self) -> None:
        logger.info("watcher: starting")
        if not self._config.webhook_configured:
            logger.warning(
                "watcher: WEBHOOK_URL is not set — running in monitor-only mode. "
                "Focus changes will be logged but not sent anywhere."
            )
        self._detector.start()

    def stop(self) -> None:
        logger.info("watcher: stopping")
        self._detector.stop()
        with self._lock:
            if self._debounce_timer:
                self._debounce_timer.cancel()
                self._debounce_timer = None

    def run_forever(self) -> None:
        """Block the calling thread until KeyboardInterrupt."""
        self.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("watcher: interrupted by user")
        finally:
            self.stop()

    # ------------------------------------------------------------------
    # Internal: focus change handler (called from detector thread)
    # ------------------------------------------------------------------

    def _on_focus_change(self, state: FocusState) -> None:
        """Receive a FocusState from the detector and schedule debounced processing."""
        with self._lock:
            self._pending_state = state
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
            self._debounce_timer = threading.Timer(
                self._config.debounce_seconds,
                self._process_debounced,
            )
            self._debounce_timer.daemon = True
            self._debounce_timer.start()

    def _process_debounced(self) -> None:
        """Called after debounce window — evaluate and potentially sync."""
        with self._lock:
            state = self._pending_state
            self._pending_state = None
            self._debounce_timer = None

        if state is None:
            return

        self._evaluate_and_sync(state)

    # ------------------------------------------------------------------
    # Core evaluation logic
    # ------------------------------------------------------------------

    def _evaluate_and_sync(self, state: FocusState) -> None:
        """Decide whether to sync this state to the webhook.

        Change detection rules (any of these → emit):
          1. prev is None  — first evaluation; emit baseline regardless of state.
          2. enabled changed  — ON↔OFF transition.
          3. Both ON, effective focus_name changed  — mode switch (e.g. Sleep → DND).

        _last_raw_focus_name is updated eagerly whenever Focus is ON, before any
        gate logic, so mode-switch detection stays consistent even if an event is
        filtered or deduped.
        """
        prev = self._last_focus_state

        # ── Eagerly track the effective focus name while Focus is ON ──────────
        # Do this before any gate so that even a mode switch that is ultimately
        # filtered/deduped still updates the name for the next disable event.
        if state.is_focused:
            effective_name = state.focus_name or self._config.default_focus_name
            self._last_raw_focus_name = effective_name

        # ── Determine whether this is a meaningful change ─────────────────────
        if prev is None:
            # First evaluation — always emit so consumers know current state.
            changed = True
            change_reason = "initial baseline"
        elif prev.is_focused != state.is_focused:
            changed = True
            change_reason = "enabled changed"
        elif state.is_focused:
            # Both ON: check if the effective mode name changed.
            prev_name = prev.focus_name or self._config.default_focus_name
            curr_name = state.focus_name or self._config.default_focus_name
            changed = prev_name != curr_name
            change_reason = f"mode switch ({prev_name!r} → {curr_name!r})" if changed else ""
        else:
            # Both OFF: no change.
            changed = False
            change_reason = ""

        logger.info(
            "watcher: detected → %s%s",
            state,
            f" [CHANGED: {change_reason}]" if changed else " [no change]",
        )

        self._last_focus_state = state

        if not changed:
            return

        payload = self._build_payload(state)

        # Dedup: skip if we already successfully sent this exact payload.
        if payload == self._last_synced:
            logger.debug("watcher: payload identical to last sync — skipping")
            return

        # Filter by QUIET_FOCUS_NAMES if configured.
        if not self._should_sync(payload):
            logger.info(
                "watcher: focus_name=%r not in QUIET_FOCUS_NAMES — not syncing",
                payload.focus_name,
            )
            return

        if self._client is None:
            logger.info(
                "watcher: would sync → enabled=%s focus_name=%r (no webhook configured)",
                payload.enabled,
                payload.focus_name,
            )
            return

        logger.info(
            "watcher: syncing → enabled=%s focus_name=%r",
            payload.enabled,
            payload.focus_name,
        )
        result = self._client.send(payload.to_dict())
        self._log_result(result, payload)

        if result.success:
            self._last_synced = payload

    def _build_payload(self, state: FocusState) -> SyncPayload:
        """Build the sync payload from a FocusState.

        When Focus is ON, use the effective focus name (with default fallback).
        When Focus is OFF, always send the explicit sentinel value "Off".
        """
        if state.is_focused:
            name = state.focus_name or self._config.default_focus_name
            return SyncPayload(enabled=True, focus_name=name)
        else:
            return SyncPayload(enabled=False, focus_name="Off")

    def _should_sync(self, payload: SyncPayload) -> bool:
        """Return True if this payload should be synced.

        If QUIET_FOCUS_NAMES is configured, only sync Focus modes whose name
        appears in that list (case-insensitive). Empty list = sync all.
        """
        names = self._config.quiet_focus_names
        if not names:
            return True

        focus_lower = payload.focus_name.lower()
        allowed_lower = [n.lower() for n in names]
        return focus_lower in allowed_lower

    @staticmethod
    def _log_result(result: SyncResult, payload: SyncPayload) -> None:
        if result.success:
            logger.info(
                "watcher: sync OK | enabled=%s focus=%r | attempts=%d",
                payload.enabled,
                payload.focus_name,
                result.attempts,
            )
        else:
            logger.error(
                "watcher: sync FAILED | enabled=%s focus=%r | error=%s | attempts=%d",
                payload.enabled,
                payload.focus_name,
                result.error,
                result.attempts,
            )

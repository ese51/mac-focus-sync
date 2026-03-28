"""Tests for FocusWatcher — state tracking, debounce, dedup, filtering."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest

from hivefocus.config import Config
from hivefocus.focus_detector import FocusState
from hivefocus.webhook_client import SyncResult
from hivefocus.watcher import FocusWatcher, SyncPayload, SOURCE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config(**overrides) -> Config:
    defaults = dict(
        webhook_url="http://localhost:8000/hooks/focus",
        webhook_headers={"X-Api-Key": "secret"},
        poll_interval_seconds=10.0,
        debounce_seconds=0.0,   # instant for tests
        retry_attempts=1,
        retry_backoff_seconds=0,
        quiet_focus_names=[],
        default_focus_name="Focus",
        log_level="DEBUG",
    )
    defaults.update(overrides)
    return Config(**defaults)


def _mock_client(success: bool = True) -> MagicMock:
    client = MagicMock()
    client.send.return_value = SyncResult(success=success, attempts=1)
    return client


def _watcher(config: Config | None = None, client: MagicMock | None = None) -> FocusWatcher:
    cfg = config or _config()
    cli = client or _mock_client()
    w = FocusWatcher(cfg, client=cli)
    # Bypass the detector — tests call _evaluate_and_sync directly
    return w


def _state(is_focused: bool, name: str = "") -> FocusState:
    return FocusState(is_focused=is_focused, focus_name=name)


def _last_sent_payload(client: MagicMock) -> dict:
    """Return the dict payload from the most recent client.send() call."""
    return client.send.call_args[0][0]


# ---------------------------------------------------------------------------
# State change detection
# ---------------------------------------------------------------------------

class TestStateChangeDetection:
    def test_first_call_is_always_a_change(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        client.send.assert_called_once()
        payload = _last_sent_payload(client)
        assert payload["enabled"] is True
        assert payload["focus_name"] == "Work"

    def test_same_state_twice_does_not_sync(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        w._evaluate_and_sync(_state(True, "Work"))
        assert client.send.call_count == 1

    def test_off_after_on_syncs_disable(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        w._evaluate_and_sync(_state(False, ""))

        assert client.send.call_count == 2
        enable_payload = client.send.call_args_list[0][0][0]
        disable_payload = client.send.call_args_list[1][0][0]
        assert enable_payload["enabled"] is True
        assert enable_payload["focus_name"] == "Sleep"
        assert disable_payload["enabled"] is False
        assert disable_payload["focus_name"] == "Sleep"  # name carried over from ON state

    def test_disable_carries_previous_focus_name(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Personal"))
        w._evaluate_and_sync(_state(False, ""))

        disable_payload = client.send.call_args_list[1][0][0]
        assert disable_payload["focus_name"] == "Personal"

    def test_on_to_off_to_on_syncs_three_times(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        w._evaluate_and_sync(_state(False, ""))
        w._evaluate_and_sync(_state(True, "Work"))
        assert client.send.call_count == 3

    def test_default_focus_name_used_when_name_unknown(self):
        w = _watcher(config=_config(default_focus_name="MyFocus"))
        client = w._client
        w._evaluate_and_sync(_state(True, ""))   # no name from macOS
        payload = _last_sent_payload(client)
        assert payload["focus_name"] == "MyFocus"


# ---------------------------------------------------------------------------
# Payload shape
# ---------------------------------------------------------------------------

class TestPayloadShape:
    def test_payload_contains_required_fields(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        payload = _last_sent_payload(client)
        assert "enabled" in payload
        assert "focus_name" in payload
        assert "source" in payload
        assert "timestamp" in payload

    def test_source_is_hivefocus(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        assert _last_sent_payload(client)["source"] == SOURCE

    def test_timestamp_is_iso8601(self):
        import re
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        ts = _last_sent_payload(client)["timestamp"]
        assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", ts)


# ---------------------------------------------------------------------------
# Duplicate suppression
# ---------------------------------------------------------------------------

class TestDuplicateSuppression:
    def test_failed_sync_not_recorded_as_last_synced(self):
        """If sync fails, the next state-change should still attempt to sync."""
        client = _mock_client(success=False)
        w = _watcher(client=client)
        w._evaluate_and_sync(_state(True, "Work"))   # fails
        w._evaluate_and_sync(_state(False, ""))      # state changes → sync attempted
        w._evaluate_and_sync(_state(True, "Work"))   # back on → sync attempted
        assert client.send.call_count == 3

    def test_duplicate_after_successful_sync_is_skipped(self):
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        w._evaluate_and_sync(_state(True, "Work"))  # same as last sync → skip
        assert client.send.call_count == 1


# ---------------------------------------------------------------------------
# Monitor-only mode (no webhook configured)
# ---------------------------------------------------------------------------

class TestMonitorOnlyMode:
    def test_no_send_when_webhook_url_empty(self):
        cfg = _config(webhook_url="", webhook_headers={})
        # FocusWatcher sets client=None when webhook_url is empty
        w = FocusWatcher(cfg, client=None)
        # Should not raise; just log
        w._evaluate_and_sync(_state(True, "Work"))


# ---------------------------------------------------------------------------
# QUIET_FOCUS_NAMES filter
# ---------------------------------------------------------------------------

class TestQuietFocusNamesFilter:
    def test_sync_when_name_matches_filter(self):
        w = _watcher(config=_config(quiet_focus_names=["Sleep", "Work"]))
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        client.send.assert_called_once()

    def test_skip_when_name_not_in_filter(self):
        w = _watcher(config=_config(quiet_focus_names=["Sleep"]))
        client = w._client
        w._evaluate_and_sync(_state(True, "Personal"))
        client.send.assert_not_called()

    def test_filter_is_case_insensitive(self):
        w = _watcher(config=_config(quiet_focus_names=["sleep"]))
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        client.send.assert_called_once()

    def test_empty_filter_syncs_all(self):
        w = _watcher(config=_config(quiet_focus_names=[]))
        client = w._client
        w._evaluate_and_sync(_state(True, "Personal"))
        w._evaluate_and_sync(_state(False, ""))
        assert client.send.call_count == 2


# ---------------------------------------------------------------------------
# Debounce
# ---------------------------------------------------------------------------

class TestDebounce:
    def test_rapid_changes_result_in_one_sync(self):
        """Multiple calls within the debounce window collapse to the last one."""
        cfg = _config(debounce_seconds=0.05)
        client = _mock_client()
        w = FocusWatcher(cfg, client=client)

        for _ in range(5):
            w._on_focus_change(_state(True, "Work"))

        time.sleep(0.2)
        assert client.send.call_count == 1

    def test_debounce_fires_after_quiet_period(self):
        cfg = _config(debounce_seconds=0.05)
        client = _mock_client()
        w = FocusWatcher(cfg, client=client)

        w._on_focus_change(_state(True, "Work"))
        time.sleep(0.2)

        assert client.send.call_count == 1
        payload = _last_sent_payload(client)
        assert payload["enabled"] is True
        assert payload["focus_name"] == "Work"


# ---------------------------------------------------------------------------
# SyncPayload equality
# ---------------------------------------------------------------------------

class TestSyncPayloadEquality:
    def test_equal_when_same(self):
        assert SyncPayload(True, "Work") == SyncPayload(True, "Work")

    def test_not_equal_different_enabled(self):
        assert SyncPayload(True, "Work") != SyncPayload(False, "Work")

    def test_not_equal_different_name(self):
        assert SyncPayload(True, "Work") != SyncPayload(True, "Sleep")

    def test_not_equal_to_non_payload(self):
        assert SyncPayload(True, "Work") != "not a payload"


# ---------------------------------------------------------------------------
# SyncPayload.to_dict
# ---------------------------------------------------------------------------

class TestSyncPayloadToDict:
    def test_to_dict_contains_all_fields(self):
        p = SyncPayload(True, "Work")
        d = p.to_dict()
        assert d["enabled"] is True
        assert d["focus_name"] == "Work"
        assert d["source"] == SOURCE
        assert "timestamp" in d

    def test_to_dict_disabled(self):
        p = SyncPayload(False, "Sleep")
        d = p.to_dict()
        assert d["enabled"] is False
        assert d["focus_name"] == "Sleep"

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


def _all_sent_payloads(client: MagicMock) -> list[dict]:
    """Return all dict payloads from all client.send() calls in order."""
    return [call[0][0] for call in client.send.call_args_list]


# ---------------------------------------------------------------------------
# Basic state change detection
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
        payloads = _all_sent_payloads(client)
        assert payloads[0]["enabled"] is True
        assert payloads[0]["focus_name"] == "Sleep"
        assert payloads[1]["enabled"] is False
        assert payloads[1]["focus_name"] == "Off"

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
# Mode switch (ON → different ON) — the previously broken scenarios
# ---------------------------------------------------------------------------

class TestModeSwitch:
    def test_sleep_to_dnd_emits_new_event(self):
        """Switching from Sleep to DND while Focus stays ON must send a new event."""
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        w._evaluate_and_sync(_state(True, "Do Not Disturb"))

        assert client.send.call_count == 2
        payloads = _all_sent_payloads(client)
        assert payloads[0]["enabled"] is True
        assert payloads[0]["focus_name"] == "Sleep"
        assert payloads[1]["enabled"] is True
        assert payloads[1]["focus_name"] == "Do Not Disturb"

    def test_mode_switch_disable_carries_latest_name(self):
        """After Sleep → DND, turning off must emit the explicit OFF sentinel."""
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        w._evaluate_and_sync(_state(True, "Do Not Disturb"))
        w._evaluate_and_sync(_state(False, ""))

        assert client.send.call_count == 3
        payloads = _all_sent_payloads(client)
        assert payloads[2]["enabled"] is False
        assert payloads[2]["focus_name"] == "Off"

    def test_full_observed_sequence_off_sleep_dnd_off(self):
        """Reproduce the exact observed bug sequence: Off→Sleep→DND→Off."""
        w = _watcher()
        client = w._client

        w._evaluate_and_sync(_state(False, ""))              # startup: Focus OFF
        w._evaluate_and_sync(_state(True, "Sleep"))          # Sleep on
        w._evaluate_and_sync(_state(True, "Do Not Disturb")) # switch to DND
        w._evaluate_and_sync(_state(False, ""))              # Focus off

        assert client.send.call_count == 4
        payloads = _all_sent_payloads(client)

        assert payloads[0]["enabled"] is False
        assert payloads[1]["enabled"] is True
        assert payloads[1]["focus_name"] == "Sleep"
        assert payloads[2]["enabled"] is True
        assert payloads[2]["focus_name"] == "Do Not Disturb"
        assert payloads[3]["enabled"] is False
        assert payloads[3]["focus_name"] == "Off"

    def test_multiple_mode_switches_emit_each_change(self):
        """Work → Sleep → Personal → Work each emit a separate event."""
        w = _watcher()
        client = w._client
        for name in ("Work", "Sleep", "Personal", "Work"):
            w._evaluate_and_sync(_state(True, name))

        assert client.send.call_count == 4
        payloads = _all_sent_payloads(client)
        assert [p["focus_name"] for p in payloads] == ["Work", "Sleep", "Personal", "Work"]

    def test_same_mode_repeated_on_polls_does_not_spam(self):
        """Repeated polls with same ON+name do not produce duplicate events."""
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        # Simulate 5 more polls reporting the same state
        for _ in range(5):
            w._evaluate_and_sync(_state(True, "Sleep"))

        assert client.send.call_count == 1

    def test_mode_switch_then_same_mode_again_no_duplicate(self):
        """Sleep → Work → Sleep: second Sleep should send (it's different from Work)."""
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        w._evaluate_and_sync(_state(True, "Work"))
        w._evaluate_and_sync(_state(True, "Sleep"))

        assert client.send.call_count == 3
        payloads = _all_sent_payloads(client)
        assert [p["focus_name"] for p in payloads] == ["Sleep", "Work", "Sleep"]

    def test_default_name_used_consistently_for_nameless_switch(self):
        """Two consecutive empty-name ON states resolve to default_name — treated as same mode."""
        w = _watcher(config=_config(default_focus_name="Focus"))
        client = w._client
        w._evaluate_and_sync(_state(True, ""))  # resolves to "Focus"
        w._evaluate_and_sync(_state(True, ""))  # same — no change
        assert client.send.call_count == 1

    def test_name_change_from_empty_to_known_is_a_switch(self):
        """Empty name (resolves to default) → named mode: treated as a mode switch."""
        w = _watcher(config=_config(default_focus_name="Focus"))
        client = w._client
        w._evaluate_and_sync(_state(True, ""))      # "Focus" (default)
        w._evaluate_and_sync(_state(True, "Sleep"))  # real name arrived

        assert client.send.call_count == 2
        payloads = _all_sent_payloads(client)
        assert payloads[0]["focus_name"] == "Focus"
        assert payloads[1]["focus_name"] == "Sleep"

    def test_last_name_tracked_even_when_mode_switch_is_filtered(self):
        """Mode tracking should stay current even if later OFF emits a fixed name."""
        w = _watcher(config=_config(quiet_focus_names=["Sleep", "Do Not Disturb"]))
        client = w._client

        w._evaluate_and_sync(_state(True, "Sleep"))
        w._evaluate_and_sync(_state(True, "Do Not Disturb"))
        w._evaluate_and_sync(_state(False, ""))

        assert client.send.call_count == 2
        payloads = _all_sent_payloads(client)
        assert [p["focus_name"] for p in payloads] == ["Sleep", "Do Not Disturb"]


# ---------------------------------------------------------------------------
# Startup baseline behaviour
# ---------------------------------------------------------------------------

class TestStartupBaseline:
    def test_initial_off_state_is_emitted(self):
        """When Focus is OFF at startup, the baseline OFF event is sent.

        This is intentional: webhook consumers need to know the current state
        the moment HiveFocus starts, without waiting for the next transition.
        """
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(False, ""))
        client.send.assert_called_once()
        payload = _last_sent_payload(client)
        assert payload["enabled"] is False

    def test_initial_on_state_is_emitted(self):
        """When Focus is ON at startup, the baseline ON event is sent."""
        w = _watcher()
        client = w._client
        w._evaluate_and_sync(_state(True, "Work"))
        client.send.assert_called_once()
        payload = _last_sent_payload(client)
        assert payload["enabled"] is True
        assert payload["focus_name"] == "Work"

    def test_initial_off_uses_off_name(self):
        """Initial OFF event always uses the explicit OFF sentinel."""
        w = _watcher(config=_config(default_focus_name="MyApp"))
        client = w._client
        w._evaluate_and_sync(_state(False, ""))
        payload = _last_sent_payload(client)
        assert payload["focus_name"] == "Off"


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

    def test_off_payload_not_reused_when_focus_filtered(self):
        w = _watcher(config=_config(quiet_focus_names=["Sleep", "Work"]))
        client = w._client
        w._evaluate_and_sync(_state(True, "Sleep"))
        w._evaluate_and_sync(_state(False, ""))

        assert client.send.call_count == 1
        payload = _last_sent_payload(client)
        assert payload["focus_name"] == "Sleep"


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

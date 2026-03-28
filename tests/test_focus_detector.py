"""Tests for FocusState and focus detection logic.

These tests do not require macOS or pyobjc — they test the Python-level
data structures and non-platform code paths.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from hivefocus.focus_detector import FocusState, _extract_focus_name_from_notification


# ---------------------------------------------------------------------------
# FocusState
# ---------------------------------------------------------------------------

class TestFocusState:
    def test_str_focused_with_name(self):
        s = FocusState(is_focused=True, focus_name="Work")
        assert "ON" in str(s)
        assert "Work" in str(s)

    def test_str_focused_without_name(self):
        s = FocusState(is_focused=True, focus_name="")
        assert "ON" in str(s)
        assert "unknown" in str(s)

    def test_str_not_focused(self):
        s = FocusState(is_focused=False, focus_name="")
        assert "OFF" in str(s)

    def test_frozen(self):
        s = FocusState(is_focused=True, focus_name="Sleep")
        with pytest.raises((AttributeError, TypeError)):
            s.is_focused = False  # type: ignore[misc]

    def test_detected_at_defaults_to_now(self):
        before = time.time()
        s = FocusState(is_focused=False, focus_name="")
        after = time.time()
        assert before <= s.detected_at <= after


# ---------------------------------------------------------------------------
# _extract_focus_name_from_notification
# ---------------------------------------------------------------------------

class TestExtractFocusName:
    def _make_notification(self, user_info: dict | None):
        mock = MagicMock()
        mock.userInfo.return_value = user_info
        return mock

    def test_returns_empty_when_no_userinfo(self):
        notif = self._make_notification(None)
        assert _extract_focus_name_from_notification(notif) == ""

    def test_returns_empty_when_empty_dict(self):
        notif = self._make_notification({})
        assert _extract_focus_name_from_notification(notif) == ""

    def test_extracts_modeName(self):
        notif = self._make_notification({"modeName": "Work"})
        assert _extract_focus_name_from_notification(notif) == "Work"

    def test_extracts_focusName(self):
        notif = self._make_notification({"focusName": "Sleep"})
        assert _extract_focus_name_from_notification(notif) == "Sleep"

    def test_extracts_name(self):
        notif = self._make_notification({"name": "Personal"})
        assert _extract_focus_name_from_notification(notif) == "Personal"

    def test_skips_non_string_values(self):
        notif = self._make_notification({"modeName": 42})
        assert _extract_focus_name_from_notification(notif) == ""

    def test_silent_on_exception(self):
        mock = MagicMock()
        mock.userInfo.side_effect = RuntimeError("boom")
        # Should not raise
        result = _extract_focus_name_from_notification(mock)
        assert result == ""


# ---------------------------------------------------------------------------
# FocusDetector — callback delivery (pyobjc-free path)
# ---------------------------------------------------------------------------

class TestFocusDetectorCallbackDelivery:
    """Tests that the detector calls the callback correctly in polling-only mode."""

    def test_emits_state_to_callback(self):
        from hivefocus.focus_detector import FocusDetector

        received: list[FocusState] = []
        detector = FocusDetector(on_change=received.append, poll_interval_seconds=99)

        # Directly call _emit to test the delivery mechanism
        state = FocusState(is_focused=True, focus_name="Work")
        detector._emit(state)

        assert len(received) == 1
        assert received[0].is_focused is True
        assert received[0].focus_name == "Work"

    def test_callback_exception_does_not_propagate(self):
        from hivefocus.focus_detector import FocusDetector

        def bad_callback(state):
            raise RuntimeError("callback exploded")

        detector = FocusDetector(on_change=bad_callback, poll_interval_seconds=99)
        # Should not raise
        detector._emit(FocusState(is_focused=False, focus_name=""))

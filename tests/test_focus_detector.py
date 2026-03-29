"""Tests for FocusState and focus detection logic.

These tests do not require macOS or pyobjc — they test the Python-level
data structures and non-platform code paths.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from hivefocus.focus_detector import (
    FocusState,
    _extract_focus_name_from_notification,
    _mode_id_to_name,
    _parse_assertions_json,
    _query_focus_state,
    _query_focus_state_from_file,
)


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
        result = _extract_focus_name_from_notification(mock)
        assert result == ""


# ---------------------------------------------------------------------------
# _mode_id_to_name — pure mapping, no I/O
# ---------------------------------------------------------------------------

class TestModeIdToName:
    def test_known_work(self):
        assert _mode_id_to_name("com.apple.focus.work") == "Work"

    def test_known_sleep(self):
        assert _mode_id_to_name("com.apple.focus.sleep") == "Sleep"

    def test_known_personal(self):
        assert _mode_id_to_name("com.apple.focus.personal") == "Personal"

    def test_known_dnd(self):
        assert _mode_id_to_name("com.apple.donotdisturb") == "Do Not Disturb"

    def test_known_dnd_new_identifier(self):
        assert _mode_id_to_name("com.apple.focus.do-not-disturb") == "Do Not Disturb"

    def test_unknown_extracts_last_component(self):
        # com.apple.focus.custom-mode → last = "custom-mode" → "Custom Mode"
        assert _mode_id_to_name("com.apple.focus.custom-mode") == "Custom Mode"

    def test_unknown_single_component(self):
        assert _mode_id_to_name("workout") == "Workout"

    def test_unknown_no_dots(self):
        # No dot — whole string used
        assert _mode_id_to_name("myfocus") == "Myfocus"

    def test_unknown_title_case(self):
        assert _mode_id_to_name("com.example.myfocus") == "Myfocus"


# ---------------------------------------------------------------------------
# _parse_assertions_json — pure logic, no I/O
# ---------------------------------------------------------------------------

# Fixtures: representative assertions JSON structures

_JSON_FOCUS_ON_WITH_ID = {
    "data": [
        {
            "storeAssertionRecords": [
                {
                    "assertionDetails": {
                        "assertionDetailsModeIdentifier": "com.apple.focus.work",
                        "assertionDetailsStartDate": 751234567.0,
                    },
                    "assertionClientDetails": {
                        "assertionClientDetailsBundleIdentifier": "com.apple.controlcenter",
                    },
                }
            ]
        }
    ]
}

_JSON_FOCUS_ON_NO_ID = {
    "data": [{"storeAssertionRecords": [{"assertionDetails": {}}]}]
}

_JSON_FOCUS_OFF_EMPTY_RECORDS = {
    "data": [{"storeAssertionRecords": []}]
}

_JSON_FOCUS_OFF_MISSING_RECORDS = {
    "data": [{}]
}

_JSON_FOCUS_OFF_EMPTY_DATA = {
    "data": []
}


class TestParseAssertionsJson:
    def test_focus_on_with_known_mode_id(self):
        is_focused, mode_id = _parse_assertions_json(_JSON_FOCUS_ON_WITH_ID)
        assert is_focused is True
        assert mode_id == "com.apple.focus.work"

    def test_focus_on_without_mode_id(self):
        is_focused, mode_id = _parse_assertions_json(_JSON_FOCUS_ON_NO_ID)
        assert is_focused is True
        assert mode_id == ""

    def test_focus_on_falls_back_to_alternative_identifier_in_record(self):
        data = {
            "data": [
                {
                    "storeAssertionRecords": [
                        {
                            "assertionDetails": {},
                            "metadata": {
                                "modeIdentifier": "com.apple.focus.do-not-disturb"
                            },
                        }
                    ]
                }
            ]
        }
        is_focused, mode_id = _parse_assertions_json(data)
        assert is_focused is True
        assert mode_id == "com.apple.focus.do-not-disturb"

    def test_focus_off_empty_records(self):
        is_focused, mode_id = _parse_assertions_json(_JSON_FOCUS_OFF_EMPTY_RECORDS)
        assert is_focused is False
        assert mode_id == ""

    def test_focus_off_missing_records_key(self):
        is_focused, _ = _parse_assertions_json(_JSON_FOCUS_OFF_MISSING_RECORDS)
        assert is_focused is False

    def test_focus_off_empty_data_list(self):
        is_focused, _ = _parse_assertions_json(_JSON_FOCUS_OFF_EMPTY_DATA)
        assert is_focused is False

    def test_not_a_dict(self):
        is_focused, _ = _parse_assertions_json([])
        assert is_focused is False

    def test_none_input(self):
        is_focused, _ = _parse_assertions_json(None)
        assert is_focused is False

    def test_missing_data_key(self):
        is_focused, _ = _parse_assertions_json({"other": []})
        assert is_focused is False

    def test_data_not_a_list(self):
        is_focused, _ = _parse_assertions_json({"data": "wrong"})
        assert is_focused is False

    def test_multiple_records_returns_first_mode_id(self):
        data = {
            "data": [
                {
                    "storeAssertionRecords": [
                        {"assertionDetails": {"assertionDetailsModeIdentifier": "com.apple.focus.sleep"}},
                        {"assertionDetails": {"assertionDetailsModeIdentifier": "com.apple.focus.work"}},
                    ]
                }
            ]
        }
        is_focused, mode_id = _parse_assertions_json(data)
        assert is_focused is True
        assert mode_id == "com.apple.focus.sleep"

    def test_record_with_non_dict_details(self):
        data = {
            "data": [{"storeAssertionRecords": [{"assertionDetails": "bad"}]}]
        }
        is_focused, mode_id = _parse_assertions_json(data)
        assert is_focused is True  # records exist → focused
        assert mode_id == ""       # but no valid mode id

    def test_sleep_focus(self):
        data = {
            "data": [
                {
                    "storeAssertionRecords": [
                        {
                            "assertionDetails": {
                                "assertionDetailsModeIdentifier": "com.apple.focus.sleep"
                            }
                        }
                    ]
                }
            ]
        }
        is_focused, mode_id = _parse_assertions_json(data)
        assert is_focused is True
        assert mode_id == "com.apple.focus.sleep"


# ---------------------------------------------------------------------------
# _query_focus_state_from_file — with temp file
# ---------------------------------------------------------------------------

class TestQueryFocusStateFromFile:
    def test_returns_focused_true_with_active_assertions(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text(
            '{"data":[{"storeAssertionRecords":[{"assertionDetails":{"assertionDetailsModeIdentifier":"com.apple.focus.work"}}]}]}'
        )
        with patch(
            "hivefocus.focus_detector._DND_ASSERTIONS_PATHS",
            [str(f)],
        ):
            result = _query_focus_state_from_file("Fallback")
        assert result is not None
        assert result.is_focused is True
        assert result.focus_name == "Work"

    def test_returns_focused_false_with_empty_records(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text('{"data":[{"storeAssertionRecords":[]}]}')
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state_from_file("Fallback")
        assert result is not None
        assert result.is_focused is False

    def test_returns_none_when_no_file(self, tmp_path):
        missing = tmp_path / "NoSuchFile.json"
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(missing)]):
            result = _query_focus_state_from_file("Fallback")
        assert result is None

    def test_returns_none_on_invalid_json(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text("not json {{{")
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state_from_file("Fallback")
        assert result is None

    def test_uses_dnd_when_no_mode_id(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text('{"data":[{"storeAssertionRecords":[{"assertionDetails":{}}]}]}')
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state_from_file("Default")
        assert result is not None
        assert result.is_focused is True
        assert result.focus_name == "Do Not Disturb"

    def test_preserves_explicit_non_generic_fallback_when_no_mode_id(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text('{"data":[{"storeAssertionRecords":[{"assertionDetails":{}}]}]}')
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state_from_file("MyFocus")
        assert result is not None
        assert result.is_focused is True
        assert result.focus_name == "MyFocus"

    def test_mode_id_mapped_to_name(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text(
            '{"data":[{"storeAssertionRecords":[{"assertionDetails":{"assertionDetailsModeIdentifier":"com.apple.focus.sleep"}}]}]}'
        )
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state_from_file("Fallback")
        assert result is not None
        assert result.focus_name == "Sleep"

    def test_dnd_mode_id_mapped_to_name(self, tmp_path):
        f = tmp_path / "Assertions.json"
        f.write_text(
            '{"data":[{"storeAssertionRecords":[{"assertionDetails":{"assertionDetailsModeIdentifier":"com.apple.focus.do-not-disturb"}}]}]}'
        )
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state_from_file("Fallback")
        assert result is not None
        assert result.focus_name == "Do Not Disturb"

    def test_tries_multiple_paths_in_order(self, tmp_path):
        missing = tmp_path / "Missing.json"
        real = tmp_path / "Assertions.json"
        real.write_text('{"data":[{"storeAssertionRecords":[]}]}')
        with patch(
            "hivefocus.focus_detector._DND_ASSERTIONS_PATHS",
            [str(missing), str(real)],
        ):
            result = _query_focus_state_from_file()
        assert result is not None
        assert result.is_focused is False


# ---------------------------------------------------------------------------
# _query_focus_state — strategy cascade
# ---------------------------------------------------------------------------

class TestQueryFocusStateStrategyOrder:
    """Tests for the strategy cascade in _query_focus_state."""

    def test_file_strategy_wins_when_available(self, tmp_path):
        """When the assertions file is available it is used, not Intents API."""
        f = tmp_path / "Assertions.json"
        f.write_text(
            '{"data":[{"storeAssertionRecords":[{"assertionDetails":{"assertionDetailsModeIdentifier":"com.apple.focus.work"}}]}]}'
        )
        with (
            patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake_intents = MagicMock()
            with patch.dict(sys.modules, {"Intents": fake_intents}):
                result = _query_focus_state("Fallback")
        # File says focused — Intents should never have been called
        assert result.is_focused is True
        assert result.focus_name == "Work"
        fake_intents.INFocusStatusCenter.defaultCenter.assert_not_called()

    def test_falls_through_to_intents_when_file_missing(self, tmp_path):
        """When assertions file is absent, Intents API is tried."""
        missing = tmp_path / "NoFile.json"
        mock_status = MagicMock()
        mock_status.isFocused.return_value = True
        mock_center = MagicMock()
        mock_center.focusStatus.return_value = mock_status

        with (
            patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(missing)]),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake_intents = MagicMock()
            fake_intents.INFocusStatusCenter.defaultCenter.return_value = mock_center
            with patch.dict(sys.modules, {"Intents": fake_intents}):
                result = _query_focus_state("Work")

        assert result.is_focused is True

    def test_returns_false_when_all_strategies_fail(self, tmp_path):
        """When file is missing and pyobjc is unavailable, returns Focus OFF."""
        missing = tmp_path / "NoFile.json"
        with (
            patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(missing)]),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", False),
        ):
            result = _query_focus_state("Fallback")
        assert result.is_focused is False
        assert result.focus_name == ""

    def test_file_focused_false_is_trusted(self, tmp_path):
        """File saying Focus OFF is returned directly — Intents not consulted."""
        f = tmp_path / "Assertions.json"
        f.write_text('{"data":[{"storeAssertionRecords":[]}]}')
        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            result = _query_focus_state("Fallback")
        assert result.is_focused is False


# ---------------------------------------------------------------------------
# _query_focus_state — Intents API path (file unavailable)
# ---------------------------------------------------------------------------

class TestQueryFocusStateIntents:
    """Tests for the Intents API path when the assertions file is not available."""

    def _patch_no_file(self, tmp_path):
        missing = str(tmp_path / "NoFile.json")
        return patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [missing])

    def _make_status(self, val):
        s = MagicMock()
        s.isFocused.return_value = val
        return s

    def test_intents_true_when_api_returns_true(self, tmp_path):
        mock_center = MagicMock()
        mock_center.focusStatus.return_value = self._make_status(True)
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake = MagicMock()
            fake.INFocusStatusCenter.defaultCenter.return_value = mock_center
            with patch.dict(sys.modules, {"Intents": fake}):
                result = _query_focus_state("Work")
        assert result.is_focused is True
        assert result.focus_name == "Work"

    def test_intents_false_when_api_returns_false(self, tmp_path):
        mock_center = MagicMock()
        mock_center.focusStatus.return_value = self._make_status(False)
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake = MagicMock()
            fake.INFocusStatusCenter.defaultCenter.return_value = mock_center
            with patch.dict(sys.modules, {"Intents": fake}):
                result = _query_focus_state("Work")
        assert result.is_focused is False

    def test_intents_false_when_status_is_none(self, tmp_path):
        mock_center = MagicMock()
        mock_center.focusStatus.return_value = None
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake = MagicMock()
            fake.INFocusStatusCenter.defaultCenter.return_value = mock_center
            with patch.dict(sys.modules, {"Intents": fake}):
                result = _query_focus_state("Work")
        assert result.is_focused is False

    def test_returns_false_when_objc_unavailable(self, tmp_path):
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", False),
        ):
            result = _query_focus_state("Work")
        assert result.is_focused is False

    def test_returns_false_on_exception(self, tmp_path):
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake = MagicMock()
            fake.INFocusStatusCenter.defaultCenter.side_effect = RuntimeError("boom")
            with patch.dict(sys.modules, {"Intents": fake}):
                result = _query_focus_state("Work")
        assert result.is_focused is False

    def test_truthy_int_treated_as_focused(self, tmp_path):
        mock_center = MagicMock()
        mock_center.focusStatus.return_value = self._make_status(1)
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake = MagicMock()
            fake.INFocusStatusCenter.defaultCenter.return_value = mock_center
            with patch.dict(sys.modules, {"Intents": fake}):
                result = _query_focus_state("Sleep")
        assert result.is_focused is True

    def test_zero_int_treated_as_not_focused(self, tmp_path):
        mock_center = MagicMock()
        mock_center.focusStatus.return_value = self._make_status(0)
        with (
            self._patch_no_file(tmp_path),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", True),
        ):
            import sys
            fake = MagicMock()
            fake.INFocusStatusCenter.defaultCenter.return_value = mock_center
            with patch.dict(sys.modules, {"Intents": fake}):
                result = _query_focus_state("Sleep")
        assert result.is_focused is False


# ---------------------------------------------------------------------------
# FocusDetector — callback delivery
# ---------------------------------------------------------------------------

class TestFocusDetectorCallbackDelivery:
    def test_emits_state_to_callback(self):
        from hivefocus.focus_detector import FocusDetector

        received: list[FocusState] = []
        detector = FocusDetector(on_change=received.append, poll_interval_seconds=99)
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
        detector._emit(FocusState(is_focused=False, focus_name=""))


# ---------------------------------------------------------------------------
# FocusDetector — loop behaviour
# ---------------------------------------------------------------------------

class TestFocusDetectorLoop:
    """Tests for the detector loop: initial emit + poll cadence."""

    def test_emits_initial_state_on_start(self, tmp_path):
        from hivefocus.focus_detector import FocusDetector

        f = tmp_path / "Assertions.json"
        f.write_text('{"data":[{"storeAssertionRecords":[]}]}')

        received: list[FocusState] = []
        stop_event = threading.Event()

        def cb(state):
            received.append(state)
            stop_event.set()

        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            detector = FocusDetector(on_change=cb, poll_interval_seconds=99)
            detector.start()
            stop_event.wait(timeout=2.0)
            detector.stop()

        assert len(received) >= 1
        assert received[0].is_focused is False

    def test_emits_multiple_states_over_polls(self, tmp_path):
        from hivefocus.focus_detector import FocusDetector

        f = tmp_path / "Assertions.json"
        f.write_text('{"data":[{"storeAssertionRecords":[]}]}')

        received: list[FocusState] = []
        enough = threading.Event()

        def cb(state):
            received.append(state)
            if len(received) >= 3:
                enough.set()

        with patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(f)]):
            detector = FocusDetector(on_change=cb, poll_interval_seconds=0.05)
            detector.start()
            enough.wait(timeout=2.0)
            detector.stop()

        assert len(received) >= 3

    def test_does_not_raise_on_start_stop(self, tmp_path):
        from hivefocus.focus_detector import FocusDetector

        missing = tmp_path / "NoFile.json"
        with (
            patch("hivefocus.focus_detector._DND_ASSERTIONS_PATHS", [str(missing)]),
            patch("hivefocus.focus_detector._OBJC_AVAILABLE", False),
        ):
            detector = FocusDetector(on_change=lambda s: None, poll_interval_seconds=0.05)
            detector.start()
            time.sleep(0.15)
            detector.stop()

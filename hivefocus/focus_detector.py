"""macOS Focus state detector.

Detection strategies
--------------------
HiveFocus uses a cascade of strategies, tried in order of reliability.
The first strategy that works on the current machine is used automatically.

STATE QUERY (how we determine current Focus on/off):
  1. DoNotDisturb assertions file  ~/Library/DoNotDisturb/DB/Assertions.json
       macOS writes this file atomically when Focus state changes.
       Pure file I/O — no API authorization, no pyobjc, no entitlements.
       Also provides the Focus mode identifier (e.g. com.apple.focus.work → "Work").
  2. INFocusStatusCenter  (Intents framework via pyobjc)
       The only public API for Focus state. Provides a boolean only; no mode name.
       Known to return 0 on some macOS/Python combinations even when Focus is active
       (authorization-scoping issues between the Python binary and the stored permission).
  3. Fallback: always returns is_focused=False.

CHANGE NOTIFICATION (how we learn that state changed):
  1. BSD notify  (libnotify.dylib via ctypes)
       Subscribes to "com.apple.donotdisturb.state.changed" via notify_register_check.
       This is a Mach-level kernel mechanism entirely separate from both
       NSDistributedNotificationCenter and NSRunLoop.  Checked by polling
       notify_check every 0.5 s — no run loop required.
       Available on every macOS with no extra permissions.
  2. NSDistributedNotificationCenter  (block-based, NSOperationQueue)
       Kept as an optional bonus channel.  May or may not fire depending on the
       macOS version, Python interpreter, and run loop state.
  3. Safety-poll at poll_interval_seconds (always active, catches anything missed).

Why INFocusStatusCenter / NSDistributedNotificationCenter are unreliable:
  - The Intents API permission is stored against the specific binary path that
    triggered the authorization dialog.  If you run Python through pyenv, a venv,
    or a different python3 than the one that got the permission, isFocused() silently
    returns 0.
  - NSDistributedNotificationCenter requires an active NSRunLoop on the receiving
    thread.  PyObjC background threads may not have the Mach port properly attached,
    so callbacks never fire.
  Both issues are bypassed by the file-based + BSD-notify approach.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# FocusState
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FocusState:
    is_focused: bool
    focus_name: str  # best-effort; may be empty if undetectable
    detected_at: float = field(default_factory=time.time)

    def __str__(self) -> str:
        if self.is_focused:
            label = self.focus_name or "unknown"
            return f"Focus ON  [{label}]"
        return "Focus OFF"


# ---------------------------------------------------------------------------
# ObjC / pyobjc availability
# ---------------------------------------------------------------------------

def _try_import_objc() -> bool:
    try:
        import objc  # noqa: F401
        from Foundation import NSDistributedNotificationCenter, NSOperationQueue  # noqa: F401
        from Intents import INFocusStatusCenter  # noqa: F401
        return True
    except ImportError:
        return False


_OBJC_AVAILABLE = _try_import_objc()

_FOCUS_CHANGED_NOTIFICATION = "com.apple.donotdisturb.state.changed"
_FOCUS_CHANGED_NOTIFICATION_NEW = "com.apple.focus.status.changed"


# ---------------------------------------------------------------------------
# BSD notify — ctypes wrapper for macOS libnotify
# ---------------------------------------------------------------------------
# notify_register_check / notify_check use a Mach-level kernel flag per token.
# The flag is set when the notification fires and cleared when notify_check reads it.
# This is completely independent of NSRunLoop and NSDistributedNotificationCenter.

_NOTIFY_STATUS_OK = 0
_NOTIFY_LIB: ctypes.CDLL | None = None
_BSD_NOTIFY_AVAILABLE = False


def _load_notify_lib() -> ctypes.CDLL | None:
    try:
        path = ctypes.util.find_library("notify") or "/usr/lib/libnotify.dylib"
        lib = ctypes.CDLL(path)
        lib.notify_register_check.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        lib.notify_register_check.restype = ctypes.c_int
        lib.notify_check.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        lib.notify_check.restype = ctypes.c_int
        lib.notify_cancel.argtypes = [ctypes.c_int]
        lib.notify_cancel.restype = ctypes.c_int
        return lib
    except (OSError, AttributeError):
        return None


if sys.platform == "darwin":
    _NOTIFY_LIB = _load_notify_lib()
    _BSD_NOTIFY_AVAILABLE = _NOTIFY_LIB is not None


def _bsd_notify_register(name: str) -> int | None:
    """Register a BSD notify token for *name*. Returns the token or None on failure."""
    if _NOTIFY_LIB is None:
        return None
    token = ctypes.c_int(0)
    ret = _NOTIFY_LIB.notify_register_check(name.encode(), ctypes.byref(token))
    if ret != _NOTIFY_STATUS_OK:
        logger.debug("focus_detector: notify_register_check('%s') failed ret=%d", name, ret)
        return None
    return token.value


def _bsd_notify_check(token: int) -> bool:
    """Return True if *name*'s notification fired since the last check (clears the flag)."""
    if _NOTIFY_LIB is None:
        return False
    check = ctypes.c_int(0)
    ret = _NOTIFY_LIB.notify_check(token, ctypes.byref(check))
    return ret == _NOTIFY_STATUS_OK and bool(check.value)


def _bsd_notify_cancel(token: int) -> None:
    if _NOTIFY_LIB is not None:
        _NOTIFY_LIB.notify_cancel(token)


# ---------------------------------------------------------------------------
# DoNotDisturb assertions file — state query
# ---------------------------------------------------------------------------

# macOS 12+ stores active Focus assertions here.  The file is written atomically
# by focusd when Focus is toggled.  storeAssertionRecords being non-empty means
# Focus is currently active.
_DND_ASSERTIONS_PATHS = [
    os.path.expanduser("~/Library/DoNotDisturb/DB/Assertions.json"),
]

# Known mode identifiers → user-visible names
_MODE_ID_NAMES: dict[str, str] = {
    "com.apple.focus.work": "Work",
    "com.apple.focus.sleep": "Sleep",
    "com.apple.focus.personal": "Personal",
    "com.apple.focus.do-not-disturb": "Do Not Disturb",
    "com.apple.donotdisturb": "Do Not Disturb",
    "com.apple.focus.driving": "Driving",
    "com.apple.focus.fitness": "Fitness",
    "com.apple.focus.gaming": "Gaming",
    "com.apple.focus.mindfulness": "Mindfulness",
}

_GENERIC_FOCUS_NAMES = {"", "focus", "default"}


def _mode_id_to_name(mode_id: str) -> str:
    """Map a Focus mode identifier to a user-facing name.

    Known identifiers are mapped directly.  Unknown identifiers have their
    last dot-separated component extracted and title-cased:
        com.apple.focus.custom-hobby → "Custom Hobby"
    """
    if mode_id in _MODE_ID_NAMES:
        return _MODE_ID_NAMES[mode_id]
    last = mode_id.rsplit(".", 1)[-1]
    return last.replace("-", " ").title() if last else mode_id


def _looks_like_focus_mode_identifier(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return value == "com.apple.donotdisturb" or value.startswith("com.apple.focus.")


def _iter_focus_mode_identifiers(value: object):
    """Yield Focus mode identifiers found anywhere inside *value*."""
    if isinstance(value, dict):
        preferred_keys = (
            "assertionDetailsModeIdentifier",
            "modeIdentifier",
            "focusModeIdentifier",
            "focusIdentifier",
            "identifier",
        )
        for key in preferred_keys:
            candidate = value.get(key)
            if _looks_like_focus_mode_identifier(candidate):
                yield candidate
        for nested in value.values():
            yield from _iter_focus_mode_identifiers(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _iter_focus_mode_identifiers(nested)
    elif _looks_like_focus_mode_identifier(value):
        yield value


def _resolve_focused_name(mode_id: str, fallback_name: str = "") -> str:
    """Resolve the user-facing name for an active Focus state."""
    if mode_id:
        return _mode_id_to_name(mode_id)

    fallback = fallback_name.strip()
    if fallback and fallback.lower() not in _GENERIC_FOCUS_NAMES:
        return fallback

    return "Do Not Disturb"


def _parse_assertions_json(data: object) -> tuple[bool, str]:
    """Parse the DoNotDisturb assertions JSON.

    Returns ``(is_focused, mode_identifier)``.
    ``mode_identifier`` may be empty if the identifier was not found in the data.

    Expected structure (macOS 12–15)::

        {
          "data": [
            {
              "storeAssertionRecords": [
                {
                  "assertionDetails": {
                    "assertionDetailsModeIdentifier": "com.apple.focus.work"
                  }
                }
              ]
            }
          ]
        }

    When Focus is OFF, ``storeAssertionRecords`` is an empty list.
    """
    if not isinstance(data, dict):
        return False, ""
    items = data.get("data")
    if not isinstance(items, list):
        return False, ""
    for item in items:
        if not isinstance(item, dict):
            continue
        records = item.get("storeAssertionRecords")
        if not isinstance(records, list) or not records:
            continue
        # Focus is active — try to extract the mode identifier
        for record in records:
            if not isinstance(record, dict):
                continue
            details = record.get("assertionDetails", {})
            if isinstance(details, dict):
                mode_id = details.get("assertionDetailsModeIdentifier", "")
                if isinstance(mode_id, str) and mode_id:
                    return True, mode_id
            for mode_id in _iter_focus_mode_identifiers(record):
                return True, mode_id
        return True, ""  # records present but no identifier
    return False, ""


def _query_focus_state_from_file(fallback_name: str = "") -> FocusState | None:
    """Read Focus state from the DoNotDisturb assertions file.

    Returns ``None`` if the file does not exist or cannot be read — the caller
    should fall back to the next available strategy.  Returns a ``FocusState``
    (is_focused True or False) when the file is successfully parsed.
    """
    for path in _DND_ASSERTIONS_PATHS:
        try:
            with open(path) as fh:
                data = json.load(fh)
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError) as exc:
            # Mid-write race or unexpected format — skip this path
            logger.debug("focus_detector: could not parse assertions file %s: %s", path, exc)
            continue

        is_focused, mode_id = _parse_assertions_json(data)
        if is_focused:
            name = _resolve_focused_name(mode_id, fallback_name)
        else:
            name = ""
        logger.debug(
            "focus_detector: assertions file → is_focused=%s mode_id=%r name=%r",
            is_focused, mode_id, name,
        )
        return FocusState(is_focused=is_focused, focus_name=name)

    return None  # no assertions file found


# ---------------------------------------------------------------------------
# Intents API state query (secondary — may be unreliable)
# ---------------------------------------------------------------------------

def _query_focus_state_intents(fallback_name: str = "") -> FocusState | None:
    """Query via INFocusStatusCenter. Returns None on any failure or if unavailable."""
    if not _OBJC_AVAILABLE:
        return None
    try:
        from Intents import INFocusStatusCenter
        center = INFocusStatusCenter.defaultCenter()
        status = center.focusStatus()
        if status is None:
            logger.debug("focus_detector: focusStatus() returned None (not authorized?)")
            return None
        raw_val = status.isFocused()
        logger.debug(
            "focus_detector: focusStatus().isFocused()=%r (type=%s)",
            raw_val, type(raw_val).__name__,
        )
        is_focused = bool(raw_val) if raw_val is not None else False
        return FocusState(
            is_focused=is_focused,
            focus_name=fallback_name if is_focused else "",
        )
    except Exception as exc:
        logger.warning("focus_detector: error querying INFocusStatusCenter: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Unified state query — strategy cascade
# ---------------------------------------------------------------------------

def _query_focus_state(fallback_name: str = "") -> FocusState:
    """Query Focus state using the best available strategy.

    Tries strategies in order:
    1. DoNotDisturb assertions file (reliable, no permissions needed)
    2. INFocusStatusCenter via pyobjc (may be unreliable on some machines)
    3. Fallback: Focus OFF
    """
    state = _query_focus_state_from_file(fallback_name)
    if state is not None:
        return state

    state = _query_focus_state_intents(fallback_name)
    if state is not None:
        return state

    logger.debug("focus_detector: no state strategy available, returning OFF")
    return FocusState(is_focused=False, focus_name="")


# ---------------------------------------------------------------------------
# Authorization request (one-time, interactive)
# ---------------------------------------------------------------------------

def request_authorization() -> bool:
    """Request user permission to access Focus status via the Intents API.

    This is still called at startup for the INFocusStatusCenter path.
    The file-based path does not require authorization.
    """
    if not _OBJC_AVAILABLE:
        logger.warning("focus_detector: pyobjc not available — cannot request Intents authorization")
        return False

    from Intents import INFocusStatusCenter, INFocusStatusAuthorizationStatusAuthorized

    center = INFocusStatusCenter.defaultCenter()
    current = center.authorizationStatus()
    logger.debug("focus_detector: authorizationStatus()=%r", current)

    if current == INFocusStatusAuthorizationStatusAuthorized:
        return True

    granted = threading.Event()
    result: list[bool] = []

    def handler(status):
        result.append(status == INFocusStatusAuthorizationStatusAuthorized)
        granted.set()

    center.requestAuthorizationWithCompletionHandler_(handler)
    granted.wait(timeout=30)
    authorized = bool(result and result[0])
    if not authorized:
        logger.warning("focus_detector: Focus status authorization denied or timed out")
    return authorized


# ---------------------------------------------------------------------------
# Notification extraction helper (from NSDC notification userInfo)
# ---------------------------------------------------------------------------

def _extract_focus_name_from_notification(notification) -> str:
    """Best-effort extraction of focus name from NSNotification userInfo."""
    try:
        info = notification.userInfo()
        if not info:
            return ""
        for key in ("modeName", "focusName", "name", "mode", "focusIdentifier"):
            val = info.get(key)
            if val and isinstance(val, str):
                return str(val)
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Strategy probe & logging
# ---------------------------------------------------------------------------

def _log_active_strategies() -> None:
    """Log which state and notification strategies are available at startup."""
    file_path = next(
        (p for p in _DND_ASSERTIONS_PATHS if os.path.exists(p)),
        None,
    )
    if file_path:
        logger.info("focus_detector: state strategy  = assertions_file  (%s)", file_path)
    elif _OBJC_AVAILABLE:
        logger.info(
            "focus_detector: state strategy  = intents_api  "
            "(assertions file not found — may be unreliable)"
        )
    else:
        logger.warning(
            "focus_detector: state strategy  = NONE  "
            "(assertions file not found AND pyobjc unavailable — always OFF)"
        )

    if _BSD_NOTIFY_AVAILABLE:
        logger.info(
            "focus_detector: notify strategy = bsd_notify  "
            "(kernel-level, ~0.5 s latency, no NSRunLoop)"
        )
    elif _OBJC_AVAILABLE:
        logger.info(
            "focus_detector: notify strategy = nsdc_block  "
            "(may not fire on all macOS/Python combinations)"
        )
    else:
        logger.warning(
            "focus_detector: notify strategy = polling_only  "
            "(neither BSD notify nor pyobjc available)"
        )


# ---------------------------------------------------------------------------
# FocusDetector
# ---------------------------------------------------------------------------

class FocusDetector:
    """Detects macOS Focus state changes and notifies a callback.

    Uses a cascade of strategies to maximise reliability across macOS versions
    and Python interpreter configurations.  See module docstring for details.
    """

    def __init__(
        self,
        on_change: Callable[[FocusState], None],
        poll_interval_seconds: float = 10.0,
        default_focus_name: str = "Focus",
    ) -> None:
        self._on_change = on_change
        self._poll_interval = poll_interval_seconds
        self._default_focus_name = default_focus_name
        self._running = False
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="hivefocus-detector"
        )
        self._thread.start()
        logger.info("focus_detector: started (poll_interval=%.1fs)", self._poll_interval)

    def stop(self) -> None:
        self._running = False
        logger.info("focus_detector: stopped")

    def current_state(self) -> FocusState:
        return _query_focus_state(self._default_focus_name)

    # ------------------------------------------------------------------
    # Detection loop
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        """Unified detection loop using all available strategies."""
        _log_active_strategies()

        # Optional: NSDistributedNotificationCenter block observer.
        # May fire on some machines; kept as a bonus channel.
        nsdc_tokens: list = []
        if _OBJC_AVAILABLE:
            nsdc_tokens = self._setup_nsdc_observers()

        # BSD notify registration — reliable kernel-level change detection.
        bsd_tokens: dict[str, int] = {}
        for name in (_FOCUS_CHANGED_NOTIFICATION, _FOCUS_CHANGED_NOTIFICATION_NEW):
            token = _bsd_notify_register(name)
            if token is not None:
                bsd_tokens[name] = token
                logger.info(
                    "focus_detector: BSD notify registered for %s (token=%d)", name, token
                )

        if not bsd_tokens and not _OBJC_AVAILABLE:
            logger.warning(
                "focus_detector: no real-time notification available — polling only"
            )

        # Emit initial state
        initial = _query_focus_state(self._default_focus_name)
        logger.info("focus_detector: initial state → %s", initial)
        self._emit(initial)

        # Inner loop interval: fast enough for BSD notify checks, but bounded.
        # For small poll_interval values (e.g. in tests) we honour that interval.
        check_interval = min(0.5, self._poll_interval)
        time_since_poll = 0.0
        poll_count = 0

        while self._running:
            time.sleep(check_interval)
            if not self._running:
                break

            time_since_poll += check_interval

            # Check BSD notify tokens
            for notif_name, token in bsd_tokens.items():
                if _bsd_notify_check(token):
                    state = _query_focus_state(self._default_focus_name)
                    logger.info(
                        "focus_detector: BSD notify fired (%s) → %s", notif_name, state
                    )
                    self._emit(state)
                    time_since_poll = 0.0  # reset poll countdown after a notification

            # Safety poll at poll_interval cadence
            if time_since_poll >= self._poll_interval:
                time_since_poll = 0.0
                poll_count += 1
                polled = _query_focus_state(self._default_focus_name)
                logger.info("focus_detector: poll #%d → %s", poll_count, polled)
                self._emit(polled)

        # Cleanup
        for token in bsd_tokens.values():
            _bsd_notify_cancel(token)
        if nsdc_tokens and _OBJC_AVAILABLE:
            from Foundation import NSDistributedNotificationCenter
            dc = NSDistributedNotificationCenter.defaultCenter()
            for t in nsdc_tokens:
                dc.removeObserver_(t)
        logger.info("focus_detector: observers removed")

    def _setup_nsdc_observers(self) -> list:
        """Register NSDistributedNotificationCenter block observers. Returns tokens."""
        from Foundation import NSDistributedNotificationCenter, NSOperationQueue

        notif_queue = NSOperationQueue.new()
        notif_queue.setMaxConcurrentOperationCount_(1)
        center = NSDistributedNotificationCenter.defaultCenter()
        tokens = []

        def _make_handler(notification_name: str):
            def _on_notification(notification):
                raw_info = {}
                try:
                    ui = notification.userInfo()
                    raw_info = dict(ui) if ui else {}
                except Exception:
                    pass
                logger.info(
                    "focus_detector: NSDC notification (%s) | userInfo=%s",
                    notification_name, raw_info or "(empty)",
                )
                name = _extract_focus_name_from_notification(notification)
                state = _query_focus_state(name or self._default_focus_name)
                logger.info("focus_detector: NSDC notification → %s", state)
                self._emit(state)
            return _on_notification

        for notif_name in (_FOCUS_CHANGED_NOTIFICATION, _FOCUS_CHANGED_NOTIFICATION_NEW):
            t = center.addObserverForName_object_queue_usingBlock_(
                notif_name, None, notif_queue, _make_handler(notif_name)
            )
            tokens.append(t)
            logger.info("focus_detector: NSDC subscribed to %s", notif_name)

        return tokens

    def _emit(self, state: FocusState) -> None:
        """Deliver state to the callback (no dedup here — watcher handles that)."""
        try:
            self._on_change(state)
        except Exception as exc:
            logger.error("focus_detector: on_change callback raised: %s", exc)

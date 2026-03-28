"""macOS Focus state detector.

Detection strategy
------------------
macOS exposes Focus state through the Intents framework (INFocusStatusCenter),
which is the only public API available without special entitlements.

LIMITATION: INFocusStatusCenter only provides a boolean (isFocused / not
focused). The public API does NOT expose the Focus mode name (e.g. "Work",
"Sleep", "Personal"). The name is locked behind the private Focus.framework
and the NEFocusStatusCenter entitlement, neither of which is available to
an unsigned CLI process.

Approach used here:
  1. Subscribe to the "com.apple.donotdisturb.state.changed" distributed
     notification for real-time change events (no busy-polling needed).
  2. On each notification (or poll tick), query INFocusStatusCenter for the
     current isFocused boolean.
  3. Attempt to extract a focus name from the notification userInfo dict.
     Apple does not document this dict, so it may be empty — we try and fall
     back gracefully.
  4. The caller receives FocusState objects and decides what to do.

Authorization:
  The first time this runs, macOS may show a permission dialog asking whether
  the app (Python / Terminal) can access Focus status. The user must accept
  once. After that it is stored in System Settings → Privacy & Security →
  Focus.

  If authorization is denied, INFocusStatusCenter.focusStatus() returns nil
  and we fall back to reporting is_focused=False with a warning.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# FocusState — the value we pass around the system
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
# Platform import helpers — gracefully degrade in test / non-macOS envs
# ---------------------------------------------------------------------------

def _try_import_objc():
    try:
        import objc  # noqa: F401
        from Foundation import (  # noqa: F401
            NSDistributedNotificationCenter,
            NSObject,
            NSRunLoop,
            NSDate,
        )
        from Intents import INFocusStatusCenter
        return True
    except ImportError:
        return False


_OBJC_AVAILABLE = _try_import_objc()

# The distributed notification name macOS posts when Focus/DND changes.
_FOCUS_CHANGED_NOTIFICATION = "com.apple.donotdisturb.state.changed"


# ---------------------------------------------------------------------------
# Authorization request (one-time, interactive)
# ---------------------------------------------------------------------------

def request_authorization() -> bool:
    """Request user permission to access Focus status.

    Shows a macOS dialog on the first call. Subsequent calls are instant.
    Returns True if authorized, False otherwise.
    """
    if not _OBJC_AVAILABLE:
        logger.warning("focus_detector: pyobjc not available — cannot request authorization")
        return False

    from Intents import INFocusStatusCenter, INFocusStatusAuthorizationStatusAuthorized

    granted = threading.Event()
    result: list[bool] = []

    def handler(status):
        result.append(status == INFocusStatusAuthorizationStatusAuthorized)
        granted.set()

    center = INFocusStatusCenter.defaultCenter()
    current = center.authorizationStatus()

    # 3 = authorized
    if current == 3:
        return True

    center.requestAuthorizationWithCompletionHandler_(handler)
    granted.wait(timeout=30)
    authorized = bool(result and result[0])
    if not authorized:
        logger.warning("focus_detector: Focus status authorization denied or timed out")
    return authorized


# ---------------------------------------------------------------------------
# Core state query
# ---------------------------------------------------------------------------

def _query_focus_state(fallback_name: str = "") -> FocusState:
    """Query the current Focus state via INFocusStatusCenter.

    Returns FocusState(is_focused=False) if pyobjc is unavailable or
    authorization is denied.
    """
    if not _OBJC_AVAILABLE:
        return FocusState(is_focused=False, focus_name="")

    try:
        from Intents import INFocusStatusCenter
        center = INFocusStatusCenter.defaultCenter()
        status = center.focusStatus()

        if status is None:
            # Happens when authorization is denied or not yet granted
            logger.debug("focus_detector: focusStatus() returned None (not authorized?)")
            return FocusState(is_focused=False, focus_name="")

        is_focused_num = status.isFocused()
        is_focused = bool(is_focused_num) if is_focused_num is not None else False
        return FocusState(is_focused=is_focused, focus_name=fallback_name if is_focused else "")

    except Exception as exc:
        logger.warning("focus_detector: error querying INFocusStatusCenter: %s", exc)
        return FocusState(is_focused=False, focus_name="")


def _extract_focus_name_from_notification(notification) -> str:
    """Best-effort extraction of focus name from NSNotification userInfo.

    Apple does not document the userInfo dict for this notification. In
    practice it tends to be empty. We try common key patterns and return
    an empty string if nothing useful is found.
    """
    try:
        info = notification.userInfo()
        if not info:
            return ""
        # Try keys seen on some macOS versions (undocumented, may change)
        for key in ("modeName", "focusName", "name", "mode", "focusIdentifier"):
            val = info.get(key)
            if val and isinstance(val, str):
                return str(val)
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# FocusDetector — the main class
# ---------------------------------------------------------------------------

class FocusDetector:
    """Detects macOS Focus state changes and notifies a callback.

    Usage:
        detector = FocusDetector(on_change=my_callback, default_focus_name="Focus")
        detector.start()
        # ... runs until detector.stop()
        detector.stop()

    The callback receives a FocusState.  It is called:
      - Immediately on start with the current state.
      - On every detected change.
      - At each poll interval as a safety net (deduplicated by the watcher).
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
        self._last_notified: FocusState | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="hivefocus-detector")
        self._thread.start()
        logger.info("focus_detector: started (poll_interval=%.1fs)", self._poll_interval)

    def stop(self) -> None:
        self._running = False
        logger.info("focus_detector: stopped")

    def current_state(self) -> FocusState:
        return _query_focus_state(self._default_focus_name)

    # ------------------------------------------------------------------
    # Internal loop
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        if _OBJC_AVAILABLE:
            self._run_loop_with_objc()
        else:
            logger.warning(
                "focus_detector: pyobjc not available — falling back to pure polling. "
                "Install pyobjc-framework-Intents for real-time detection."
            )
            self._run_loop_polling_only()

    def _run_loop_with_objc(self) -> None:
        """Run loop using NSDistributedNotificationCenter + polling fallback."""
        import objc
        from Foundation import (
            NSDistributedNotificationCenter,
            NSObject,
            NSRunLoop,
            NSDate,
        )

        detector_ref = self  # capture for use inside observer class

        class _Observer(NSObject):
            def focusStateChanged_(self, notification):
                name = _extract_focus_name_from_notification(notification)
                state = _query_focus_state(name or detector_ref._default_focus_name)
                logger.debug("focus_detector: notification received → %s", state)
                detector_ref._emit(state)

        observer = _Observer.alloc().init()
        center = NSDistributedNotificationCenter.defaultCenter()
        center.addObserver_selector_name_object_(
            observer,
            objc.selector(
                _Observer.focusStateChanged_,
                selector=b"focusStateChanged:",
                signature=b"v@:@",
            ),
            _FOCUS_CHANGED_NOTIFICATION,
            None,
        )
        logger.info(
            "focus_detector: subscribed to %s notification", _FOCUS_CHANGED_NOTIFICATION
        )

        # Emit initial state
        initial = _query_focus_state(self._default_focus_name)
        logger.info("focus_detector: initial state → %s", initial)
        self._emit(initial)

        # Run NSRunLoop, spinning for poll_interval at a time so we can check
        # self._running and also fire periodic safety polls.
        run_loop = NSRunLoop.currentRunLoop()
        while self._running:
            # Let the run loop process events (including our notifications) for
            # up to poll_interval_seconds.
            deadline = NSDate.dateWithTimeIntervalSinceNow_(self._poll_interval)
            run_loop.runUntilDate_(deadline)
            if not self._running:
                break
            # Safety-poll: catch any transitions the notification missed.
            polled = _query_focus_state(self._default_focus_name)
            self._emit(polled)

        center.removeObserver_(observer)

    def _run_loop_polling_only(self) -> None:
        """Pure polling fallback when pyobjc is unavailable."""
        initial = FocusState(is_focused=False, focus_name="")
        logger.info("focus_detector: initial state → %s (polling-only mode)", initial)
        self._emit(initial)

        while self._running:
            time.sleep(self._poll_interval)
            if not self._running:
                break
            state = FocusState(is_focused=False, focus_name="")
            self._emit(state)

    def _emit(self, state: FocusState) -> None:
        """Deliver state to the callback (no dedup here — watcher handles that)."""
        try:
            self._on_change(state)
        except Exception as exc:
            logger.error("focus_detector: on_change callback raised: %s", exc)

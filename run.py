#!/usr/bin/env python3
"""HiveFocus entry point.

Run with:
    python run.py

Or directly after chmod +x:
    ./run.py

For background / LaunchAgent use, point the plist WorkingDirectory here
and set ProgramArguments to ["/path/to/python3", "/path/to/run.py"].
"""

from __future__ import annotations

import logging
import sys

from hivefocus.config import Config
from hivefocus.focus_detector import request_authorization
from hivefocus.watcher import FocusWatcher


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )


def main() -> None:
    config = Config.from_env()

    _setup_logging(config.log_level)
    logger = logging.getLogger("hivefocus.main")

    try:
        config.validate()
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    logger.info("HiveFocus starting")
    if config.webhook_configured:
        logger.info("  Webhook URL:     %s", config.webhook_url)
        logger.info("  Custom headers:  %d configured", len(config.webhook_headers))
    else:
        logger.warning("  Webhook URL:     NOT SET — running in monitor-only mode")
    logger.info("  Poll interval:   %.0fs", config.poll_interval_seconds)
    logger.info("  Debounce:        %.1fs", config.debounce_seconds)
    logger.info("  Retry attempts:  %d", config.retry_attempts)
    if config.quiet_focus_names:
        logger.info("  Focus filter:    %s", config.quiet_focus_names)
    else:
        logger.info("  Focus filter:    ALL (syncing all Focus changes)")

    # Request macOS Focus authorization (one-time dialog, then cached)
    logger.info("Requesting Focus status authorization…")
    authorized = request_authorization()
    if not authorized:
        logger.warning(
            "Focus status authorization not granted. "
            "HiveFocus will still run but may not detect Focus state correctly. "
            "Grant access in: System Settings → Privacy & Security → Focus."
        )

    watcher = FocusWatcher(config)
    watcher.run_forever()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Render Cron Job runner: morning device access reactivation (Group 1 recovery)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from scripts.run_expiry_sync import (  # noqa: E402
    ConfigError,
    execute_cron_post,
    load_config,
)

REACTIVATION_PATH = "/api/internal/cron/reactivate-device-access"

SAFE_RESPONSE_KEYS = (
    "message",
    "run_date",
    "members_candidates",
    "members_device_synced",
    "members_disabled_on_device",
    "members_still_enabled_on_device",
)

logger = logging.getLogger("run_morning_device_reactivation")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1
    return execute_cron_post(
        config,
        path=REACTIVATION_PATH,
        safe_keys=SAFE_RESPONSE_KEYS,
        log_label="MORNING_DEVICE_REACTIVATION",
    )


if __name__ == "__main__":
    raise SystemExit(main())
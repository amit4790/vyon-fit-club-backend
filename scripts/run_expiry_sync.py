#!/usr/bin/env python3
"""Render Cron Job runner for vyon-sync-expired-memberships (one service, one schedule).

Production (``python scripts/run_expiry_sync.py scheduled``):
  - Cron ``30 1,16 * * *`` UTC → at 01:30 UTC runs morning, at 16:30 UTC runs night
  - Dispatch uses a narrow minute window around each slot (not hour-only)

Manual (``night`` / ``morning``): explicit mode for ops and tests.

Night: sync-expired-memberships + purge-attendance.
Morning: reactivate-device-access only.

See docs/device-access-cron-jobs.md.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

EXPIRY_SYNC_PATH = "/api/internal/cron/sync-expired-memberships"
PURGE_ATTENDANCE_PATH = "/api/internal/cron/purge-attendance"
REACTIVATE_DEVICE_ACCESS_PATH = "/api/internal/cron/reactivate-device-access"
DEFAULT_TIMEOUT_SECONDS = 120.0

EXECUTION_MODE_NIGHT = "night"
EXECUTION_MODE_MORNING = "morning"
EXECUTION_MODE_SCHEDULED = "scheduled"
VALID_EXECUTION_MODES = frozenset(
    {EXECUTION_MODE_NIGHT, EXECUTION_MODE_MORNING, EXECUTION_MODE_SCHEDULED}
)

# Render cron ``30 1,16 * * *`` UTC — match minute 30 only, not the whole hour.
SCHEDULED_MORNING_UTC_HOUR = 1
SCHEDULED_MORNING_UTC_MINUTE = 30
SCHEDULED_NIGHT_UTC_HOUR = 16
SCHEDULED_NIGHT_UTC_MINUTE = 30
SCHEDULED_WINDOW_MINUTES = 15

SAFE_EXPIRY_RESPONSE_KEYS = (
    "message",
    "run_date",
    "subscriptions_marked_expired",
    "members_device_synced",
    "members_disabled_on_device",
    "members_still_enabled_on_device",
)

SAFE_PURGE_RESPONSE_KEYS = (
    "message",
    "punches_deleted",
    "raw_logs_deleted",
    "retention_days",
    "punch_retention_days",
    "punch_retention_months",
    "raw_log_retention_days",
)

SAFE_REACTIVATION_RESPONSE_KEYS = (
    "message",
    "run_date",
    "members_candidates",
    "members_device_synced",
    "members_disabled_on_device",
    "members_still_enabled_on_device",
)

logger = logging.getLogger("run_expiry_sync")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so X-Cron-Secret is never sent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None


def _install_no_redirect_opener() -> None:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    urllib.request.install_opener(opener)


_install_no_redirect_opener()


class RunnerError(Exception):
    """Base error for the cron runner."""


class ConfigError(RunnerError):
    """Missing or invalid configuration."""


@dataclass(frozen=True)
class RunnerConfig:
    api_base_url: str
    cron_secret: str
    timeout_seconds: float


def _parse_timeout_seconds() -> float:
    raw = (os.environ.get("CRON_REQUEST_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError("CRON_REQUEST_TIMEOUT_SECONDS must be a number") from exc
    if value <= 0:
        raise ConfigError("CRON_REQUEST_TIMEOUT_SECONDS must be positive")
    return value


def validate_api_base_url(api_base_url: str) -> str:
    """Require HTTPS with a host; return base URL without trailing slash."""
    value = api_base_url.strip()
    if not value:
        raise ConfigError("API_BASE_URL is required")
    parsed = urlparse(value)
    if parsed.scheme.lower() != "https":
        raise ConfigError("API_BASE_URL must use https")
    if not parsed.netloc:
        raise ConfigError("API_BASE_URL must include a host")
    if parsed.username or parsed.password:
        raise ConfigError("API_BASE_URL must not include credentials")
    return value.rstrip("/")


def build_request_url(api_base_url: str, path: str) -> str:
    return f"{api_base_url}{path}"


def load_config() -> RunnerConfig:
    api_base_url = validate_api_base_url(os.environ.get("API_BASE_URL", ""))
    cron_secret = (os.environ.get("CRON_SECRET") or "").strip()
    if not cron_secret:
        raise ConfigError("CRON_SECRET is required")
    timeout_seconds = _parse_timeout_seconds()
    return RunnerConfig(
        api_base_url=api_base_url,
        cron_secret=cron_secret,
        timeout_seconds=timeout_seconds,
    )


def summarize_response_body(
    raw: bytes,
    *,
    status_code: int,
    safe_keys: tuple[str, ...],
) -> str:
    """Return a JSON summary with only known safe fields from the cron contract."""
    if status_code < 200 or status_code >= 300:
        if status_code in (401, 503):
            return json.dumps({"status_code": status_code, "detail": "withheld"})
        if not raw:
            return json.dumps({"status_code": status_code, "body": "empty"})
        return json.dumps({"status_code": status_code, "body": "non_json_or_unexpected"})

    if not raw:
        return json.dumps({"warning": "empty_success_body"})
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return json.dumps({"warning": "success_body_not_json"})
    if not isinstance(data, dict):
        return json.dumps({"warning": "success_body_not_object"})
    summary: dict[str, Any] = {key: data[key] for key in safe_keys if key in data}
    return json.dumps(summary, sort_keys=True)


def _parse_success_dict(raw: bytes, safe_keys: tuple[str, ...]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: data[key] for key in safe_keys if key in data}


def execute_cron_post(
    config: RunnerConfig,
    *,
    path: str,
    safe_keys: tuple[str, ...],
    log_label: str,
    urlopen: Any | None = None,
) -> int:
    """
    POST an internal cron endpoint. Returns 0 on success, 1 on failure.

    log_label is used in log lines (e.g. EXPIRY_SYNC, ATTENDANCE_PURGE).
    """
    opener = urlopen if urlopen is not None else urllib.request.urlopen
    url = build_request_url(config.api_base_url, path)
    started = time.perf_counter()
    logger.info(
        "[%s] Starting path=%s timeout_seconds=%.1f",
        log_label,
        path,
        config.timeout_seconds,
    )

    request = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "X-Cron-Secret": config.cron_secret,
            "Accept": "application/json",
        },
    )

    try:
        with opener(request, timeout=config.timeout_seconds) as response:
            status = getattr(response, "status", response.getcode())
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read() if exc.fp else b""
        duration_ms = int((time.perf_counter() - started) * 1000)
        summary = summarize_response_body(body, status_code=status, safe_keys=safe_keys)
        if status == 401:
            logger.error(
                "[%s] FAILED: invalid cron secret (HTTP 401) duration_ms=%d",
                log_label,
                duration_ms,
            )
        elif status == 503:
            logger.error(
                "[%s] FAILED: cron secret not configured on API (HTTP 503) duration_ms=%d",
                log_label,
                duration_ms,
            )
        elif 300 <= status < 400:
            logger.error(
                "[%s] FAILED: HTTP redirect not allowed (HTTP %s) duration_ms=%d",
                log_label,
                status,
                duration_ms,
            )
        else:
            logger.error(
                "[%s] FAILED: HTTP %s duration_ms=%d summary=%s",
                log_label,
                status,
                duration_ms,
                summary,
            )
        return 1
    except urllib.error.URLError as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        reason = exc.reason
        if isinstance(reason, TimeoutError) or (
            reason is not None and "timed out" in str(reason).lower()
        ):
            logger.error(
                "[%s] FAILED: request timed out duration_ms=%d",
                log_label,
                duration_ms,
            )
        else:
            logger.error(
                "[%s] FAILED: network error duration_ms=%d reason_type=%s",
                log_label,
                duration_ms,
                type(reason).__name__ if reason is not None else "unknown",
            )
        return 1
    except TimeoutError:
        duration_ms = int((time.perf_counter() - started) * 1000)
        logger.error("[%s] FAILED: request timed out duration_ms=%d", log_label, duration_ms)
        return 1

    duration_ms = int((time.perf_counter() - started) * 1000)
    if 300 <= status < 400:
        logger.error(
            "[%s] FAILED: HTTP redirect not allowed (HTTP %s) duration_ms=%d",
            log_label,
            status,
            duration_ms,
        )
        return 1
    if status < 200 or status >= 300:
        summary = summarize_response_body(body, status_code=status, safe_keys=safe_keys)
        logger.error(
            "[%s] FAILED: HTTP %s duration_ms=%d summary=%s",
            log_label,
            status,
            duration_ms,
            summary,
        )
        return 1

    summary = summarize_response_body(body, status_code=status, safe_keys=safe_keys)
    logger.info(
        "[%s] SUCCESS duration_ms=%d summary=%s",
        log_label,
        duration_ms,
        summary,
    )
    if log_label == "ATTENDANCE_PURGE":
        parsed = _parse_success_dict(body, safe_keys)
        if "punches_deleted" in parsed:
            logger.info("[%s] punches_deleted=%s", log_label, parsed["punches_deleted"])
        if "raw_logs_deleted" in parsed:
            logger.info("[%s] raw_logs_deleted=%s", log_label, parsed["raw_logs_deleted"])
    return 0


def execute_expiry_sync(
    config: RunnerConfig,
    *,
    urlopen: Any | None = None,
) -> int:
    """POST sync-expired-memberships. Returns 0 on success, 1 on failure."""
    return execute_cron_post(
        config,
        path=EXPIRY_SYNC_PATH,
        safe_keys=SAFE_EXPIRY_RESPONSE_KEYS,
        log_label="EXPIRY_SYNC",
        urlopen=urlopen,
    )


def execute_purge_attendance(
    config: RunnerConfig,
    *,
    urlopen: Any | None = None,
) -> int:
    """POST purge-attendance. Returns 0 on success, 1 on failure."""
    return execute_cron_post(
        config,
        path=PURGE_ATTENDANCE_PATH,
        safe_keys=SAFE_PURGE_RESPONSE_KEYS,
        log_label="ATTENDANCE_PURGE",
        urlopen=urlopen,
    )


def execute_reactivate_device_access(
    config: RunnerConfig,
    *,
    urlopen: Any | None = None,
) -> int:
    """POST reactivate-device-access. Returns 0 on success, 1 on failure."""
    return execute_cron_post(
        config,
        path=REACTIVATE_DEVICE_ACCESS_PATH,
        safe_keys=SAFE_REACTIVATION_RESPONSE_KEYS,
        log_label="MORNING_DEVICE_REACTIVATION",
        urlopen=urlopen,
    )


def parse_execution_mode(argv: list[str]) -> str:
    """
    Require exactly one mode argument: ``scheduled``, ``night``, or ``morning``.

    ``argv`` must be the full process argv (script name at index 0).
    """
    if len(argv) != 2:
        raise ConfigError(
            "Execution mode required: python scripts/run_expiry_sync.py "
            "scheduled|night|morning"
        )
    mode = argv[1].strip().lower()
    if mode not in VALID_EXECUTION_MODES:
        raise ConfigError(
            f"Invalid execution mode {argv[1]!r}; use "
            f"{EXECUTION_MODE_SCHEDULED!r}, {EXECUTION_MODE_NIGHT!r}, or "
            f"{EXECUTION_MODE_MORNING!r}"
        )
    return mode


def _utc_minute_of_day(moment: datetime) -> int:
    if moment.tzinfo is None:
        raise ConfigError("scheduled dispatch requires timezone-aware UTC time")
    utc = moment.astimezone(timezone.utc)
    return utc.hour * 60 + utc.minute


def _scheduled_window_contains(
    minute_of_day: int,
    *,
    start_hour: int,
    start_minute: int,
    window_minutes: int,
) -> bool:
    start = start_hour * 60 + start_minute
    return start <= minute_of_day < start + window_minutes


def resolve_scheduled_execution_mode(
    now_utc: datetime,
    *,
    window_minutes: int = SCHEDULED_WINDOW_MINUTES,
) -> str:
    """
    Map current UTC time to ``night`` or ``morning`` for Render ``30 1,16 * * *``.

    Valid only within ``window_minutes`` after 01:30 UTC (morning) or 16:30 UTC (night).
    Hour 01 or 16 alone is insufficient (e.g. 01:00 UTC is rejected).
    """
    minute_of_day = _utc_minute_of_day(now_utc)
    if _scheduled_window_contains(
        minute_of_day,
        start_hour=SCHEDULED_MORNING_UTC_HOUR,
        start_minute=SCHEDULED_MORNING_UTC_MINUTE,
        window_minutes=window_minutes,
    ):
        return EXECUTION_MODE_MORNING
    if _scheduled_window_contains(
        minute_of_day,
        start_hour=SCHEDULED_NIGHT_UTC_HOUR,
        start_minute=SCHEDULED_NIGHT_UTC_MINUTE,
        window_minutes=window_minutes,
    ):
        return EXECUTION_MODE_NIGHT
    raise ConfigError(
        "Scheduled runner invoked outside permitted UTC windows "
        f"(morning {SCHEDULED_MORNING_UTC_HOUR:02d}:"
        f"{SCHEDULED_MORNING_UTC_MINUTE:02d}–"
        f"{SCHEDULED_MORNING_UTC_HOUR:02d}:"
        f"{SCHEDULED_MORNING_UTC_MINUTE + window_minutes - 1:02d}, "
        f"night {SCHEDULED_NIGHT_UTC_HOUR:02d}:"
        f"{SCHEDULED_NIGHT_UTC_MINUTE:02d}–"
        f"{SCHEDULED_NIGHT_UTC_HOUR:02d}:"
        f"{SCHEDULED_NIGHT_UTC_MINUTE + window_minutes - 1:02d} UTC)"
    )


def run_scheduled_mode(
    config: RunnerConfig,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, int]:
    """
    Dispatch from ``scheduled`` mode. Returns (resolved night|morning, exit_code).
    """
    moment = now_utc if now_utc is not None else datetime.now(timezone.utc)
    resolved = resolve_scheduled_execution_mode(moment)
    logger.info(
        "Scheduled dispatch resolved execution_mode=%s at_utc=%s",
        resolved,
        moment.astimezone(timezone.utc).isoformat(),
    )
    if resolved == EXECUTION_MODE_NIGHT:
        return resolved, run_night_mode(config)
    return resolved, run_morning_mode(config)


def run_night_mode(config: RunnerConfig) -> int:
    """Membership expiry + Group 2 deactivation + attendance purge."""
    exit_code = 0
    exit_code |= _run_cron_step("EXPIRY_SYNC", lambda: execute_expiry_sync(config))
    exit_code |= _run_cron_step(
        "ATTENDANCE_PURGE",
        lambda: execute_purge_attendance(config),
    )
    return exit_code


def run_morning_mode(config: RunnerConfig) -> int:
    """Group 1 device-access recovery only."""
    return _run_cron_step(
        "MORNING_DEVICE_REACTIVATION",
        lambda: execute_reactivate_device_access(config),
    )


def _run_cron_step(log_label: str, operation: Callable[[], int]) -> int:
    """
    Run one cron step; isolate unexpected failures from the other step.

    Logs only the operation label and exception type (no message/traceback)
    so secrets from nested errors are not written to cron logs.
    """
    try:
        return operation()
    except Exception as exc:
        logger.error(
            "[%s] FAILED: unexpected exception type=%s",
            log_label,
            type(exc).__name__,
        )
        return 1


def main(argv: list[str] | None = None, *, now_utc: datetime | None = None) -> int:
    argv = argv if argv is not None else sys.argv
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        mode = parse_execution_mode(argv)
        config = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    logger.info("Cron runner starting execution_mode=%s", mode)
    resolved = mode
    try:
        if mode == EXECUTION_MODE_SCHEDULED:
            resolved, exit_code = run_scheduled_mode(config, now_utc=now_utc)
        elif mode == EXECUTION_MODE_NIGHT:
            exit_code = run_night_mode(config)
        else:
            exit_code = run_morning_mode(config)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    if exit_code != 0:
        logger.error(
            "Cron runner finished with failures (requested_mode=%s resolved_mode=%s "
            "exit_code=%d)",
            mode,
            resolved,
            exit_code,
        )
    else:
        logger.info(
            "Cron runner finished successfully (requested_mode=%s resolved_mode=%s)",
            mode,
            resolved,
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
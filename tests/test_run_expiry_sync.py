"""Unit tests for scripts/run_expiry_sync.py (no HTTP to prod/rehearsal)."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = BACKEND_DIR / "scripts" / "run_expiry_sync.py"


def _load_runner_module():
    spec = importlib.util.spec_from_file_location("run_expiry_sync", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_expiry_sync"] = module
    spec.loader.exec_module(module)
    return module


runner = _load_runner_module()

HTTPS_BASE = "https://api.example.com"
VALID_ENV = {
    "API_BASE_URL": HTTPS_BASE,
    "CRON_SECRET": "test-secret",
}
NIGHT_ARGV = ["run_expiry_sync.py", "night"]
MORNING_ARGV = ["run_expiry_sync.py", "morning"]
SCHEDULED_ARGV = ["run_expiry_sync.py", "scheduled"]


def _utc(hour: int, minute: int) -> datetime:
    return datetime(2026, 6, 15, hour, minute, tzinfo=timezone.utc)


def _success_response(payload: dict) -> MagicMock:
    body = json.dumps(payload).encode("utf-8")
    response = MagicMock()
    response.__enter__ = MagicMock(return_value=response)
    response.__exit__ = MagicMock(return_value=False)
    response.status = 200
    response.getcode = MagicMock(return_value=200)
    response.read = MagicMock(return_value=body)
    return response


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch("run_expiry_sync.urllib.request.urlopen")
def test_success_http_200(mock_urlopen):
    mock_urlopen.return_value = _success_response(
        {
            "message": "Expired membership device sync completed",
            "run_date": "2026-11-27",
            "subscriptions_marked_expired": 2,
            "members_device_synced": 3,
            "members_disabled_on_device": 1,
            "members_still_enabled_on_device": 0,
        }
    )
    config = runner.load_config()
    assert runner.execute_expiry_sync(config) == 0
    mock_urlopen.assert_called_once()
    request = mock_urlopen.call_args[0][0]
    assert request.get_full_url() == f"{HTTPS_BASE}{runner.EXPIRY_SYNC_PATH}"
    assert request.get_method() == "POST"
    assert request.headers["X-cron-secret"] == "test-secret"


@patch.dict("os.environ", {"CRON_SECRET": "x"}, clear=True)
def test_missing_api_base_url():
    with pytest.raises(runner.ConfigError, match="API_BASE_URL is required"):
        runner.load_config()


@patch.dict("os.environ", {"API_BASE_URL": HTTPS_BASE}, clear=True)
def test_missing_cron_secret():
    with pytest.raises(runner.ConfigError, match="CRON_SECRET is required"):
        runner.load_config()


@pytest.mark.parametrize(
    "api_base_url",
    [
        "http://api.example.com",
        "ftp://api.example.com",
        "https://",
        "not-a-url",
    ],
)
def test_invalid_or_non_https_url(api_base_url):
    with patch.dict(
        "os.environ",
        {"API_BASE_URL": api_base_url, "CRON_SECRET": "secret"},
        clear=True,
    ):
        with pytest.raises(runner.ConfigError):
            runner.load_config()


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_http_401():
    body = io.BytesIO(b'{"detail":"Invalid cron secret"}')
    err = urllib.error.HTTPError(
        url=f"{HTTPS_BASE}{runner.EXPIRY_SYNC_PATH}",
        code=401,
        msg="Unauthorized",
        hdrs=None,
        fp=body,
    )
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        config = runner.load_config()
        assert runner.execute_expiry_sync(config) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_http_503():
    body = io.BytesIO(b'{"detail":"Cron secret is not configured"}')
    err = urllib.error.HTTPError(
        url=f"{HTTPS_BASE}{runner.EXPIRY_SYNC_PATH}",
        code=503,
        msg="Service Unavailable",
        hdrs=None,
        fp=body,
    )
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        config = runner.load_config()
        assert runner.execute_expiry_sync(config) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_network_timeout():
    err = urllib.error.URLError("timed out")
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        config = runner.load_config()
        assert runner.execute_expiry_sync(config) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_other_non_2xx_via_http_error():
    body = io.BytesIO(b'{"detail":"Something went wrong"}')
    err = urllib.error.HTTPError(
        url=f"{HTTPS_BASE}{runner.EXPIRY_SYNC_PATH}",
        code=500,
        msg="Internal Server Error",
        hdrs=None,
        fp=body,
    )
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        config = runner.load_config()
        assert runner.execute_expiry_sync(config) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_other_non_2xx_success_channel():
    response = MagicMock()
    response.__enter__ = MagicMock(return_value=response)
    response.__exit__ = MagicMock(return_value=False)
    response.status = 418
    response.getcode = MagicMock(return_value=418)
    response.read = MagicMock(return_value=b"")
    with patch("run_expiry_sync.urllib.request.urlopen", return_value=response):
        config = runner.load_config()
        assert runner.execute_expiry_sync(config) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_redirect_not_followed_single_request():
    """A 3xx must fail with one request only; secret must not reach Location host."""
    expected_url = f"{HTTPS_BASE}{runner.EXPIRY_SYNC_PATH}"
    redirect_target = "https://evil.example.com/steal-secret"
    request_urls: list[str] = []

    def tracking_urlopen(req, timeout=None):
        _ = timeout
        request_urls.append(req.get_full_url())
        if len(request_urls) > 1:
            raise AssertionError("redirect must not trigger a second HTTP request")
        assert redirect_target not in req.get_full_url()
        raise urllib.error.HTTPError(
            expected_url,
            302,
            "Found",
            {"Location": redirect_target},
            io.BytesIO(b""),
        )

    config = runner.load_config()
    assert runner.execute_expiry_sync(config, urlopen=tracking_urlopen) == 1
    assert request_urls == [expected_url]


def test_no_redirect_handler_refuses_redirect():
    handler = runner._NoRedirectHandler()
    req = urllib.request.Request(f"{HTTPS_BASE}{runner.EXPIRY_SYNC_PATH}")
    assert (
        handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {"Location": "https://evil.example.com/"},
            "https://evil.example.com/",
        )
        is None
    )


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch("run_expiry_sync.urllib.request.urlopen")
def test_purge_attendance_success(mock_urlopen):
    mock_urlopen.return_value = _success_response(
        {
            "message": "Old attendance data purged",
            "punches_deleted": 0,
            "raw_logs_deleted": 125,
            "retention_days": 90,
            "punch_retention_days": 90,
            "punch_retention_months": 3,
            "raw_log_retention_days": 14,
            "unexpected_secret_field": "must not appear",
        }
    )
    config = runner.load_config()
    assert runner.execute_purge_attendance(config) == 0
    request = mock_urlopen.call_args[0][0]
    assert request.get_full_url() == f"{HTTPS_BASE}{runner.PURGE_ATTENDANCE_PATH}"
    assert request.get_method() == "POST"
    assert request.headers["X-cron-secret"] == "test-secret"


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_purge_attendance_http_500():
    body = io.BytesIO(b'{"detail":"db error"}')
    err = urllib.error.HTTPError(
        url=f"{HTTPS_BASE}{runner.PURGE_ATTENDANCE_PATH}",
        code=500,
        msg="Internal Server Error",
        hdrs=None,
        fp=body,
    )
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        config = runner.load_config()
        assert runner.execute_purge_attendance(config) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_purge_attendance_http_401():
    body = io.BytesIO(b'{"detail":"Invalid cron secret"}')
    err = urllib.error.HTTPError(
        url=f"{HTTPS_BASE}{runner.PURGE_ATTENDANCE_PATH}",
        code=401,
        msg="Unauthorized",
        hdrs=None,
        fp=body,
    )
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        config = runner.load_config()
        assert runner.execute_purge_attendance(config) == 1


def test_summarize_purge_response_allowlists_only_known_keys():
    raw = json.dumps(
        {
            "message": "Old attendance data purged",
            "punches_deleted": 1,
            "raw_logs_deleted": 2,
            "punch_retention_months": 3,
            "raw_log_retention_days": 14,
            "internal_trace": "hidden",
        }
    ).encode()
    summary = runner.summarize_response_body(
        raw,
        status_code=200,
        safe_keys=runner.SAFE_PURGE_RESPONSE_KEYS,
    )
    parsed = json.loads(summary)
    assert "internal_trace" not in parsed
    assert parsed["punches_deleted"] == 1
    assert parsed["raw_logs_deleted"] == 2


def _mock_urlopen_factory(
    outcomes: list[int | Exception | MagicMock],
) -> MagicMock:
    """Return urlopen mock that pops one outcome per call."""

    calls: list[urllib.request.Request] = []

    def _urlopen(req, timeout=None):
        _ = timeout
        calls.append(req)
        if not outcomes:
            raise AssertionError("unexpected extra HTTP call")
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, MagicMock):
            return outcome
        if outcome >= 400:
            raise urllib.error.HTTPError(
                req.get_full_url(),
                outcome,
                "Error",
                None,
                io.BytesIO(b'{"detail":"error"}'),
            )
        raise AssertionError("use MagicMock for success responses")

    mock = MagicMock(side_effect=_urlopen)
    mock.calls = calls  # type: ignore[attr-defined]
    return mock


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_missing_execution_mode_fails():
    assert runner.main(["run_expiry_sync.py"]) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_invalid_execution_mode_fails():
    assert runner.main(["run_expiry_sync.py", "noon"]) == 1


def test_parse_execution_mode_night_morning_and_scheduled():
    assert runner.parse_execution_mode(["script.py", "night"]) == "night"
    assert runner.parse_execution_mode(["script.py", "MORNING"]) == "morning"
    assert runner.parse_execution_mode(["script.py", "scheduled"]) == "scheduled"


def test_parse_execution_mode_rejects_missing():
    with pytest.raises(runner.ConfigError, match="Execution mode required"):
        runner.parse_execution_mode(["script.py"])


def test_parse_execution_mode_rejects_invalid():
    with pytest.raises(runner.ConfigError, match="Invalid execution mode"):
        runner.parse_execution_mode(["script.py", "weekly"])


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_main_both_success():
    expiry = _success_response(
        {
            "message": "ok",
            "run_date": "2026-12-10",
            "subscriptions_marked_expired": 0,
            "members_device_synced": 0,
            "members_disabled_on_device": 0,
            "members_still_enabled_on_device": 0,
        }
    )
    purge = _success_response(
        {
            "message": "Old attendance data purged",
            "punches_deleted": 0,
            "raw_logs_deleted": 0,
            "punch_retention_months": 3,
            "raw_log_retention_days": 14,
        }
    )
    mock = _mock_urlopen_factory([expiry, purge])
    with patch("run_expiry_sync.urllib.request.urlopen", mock):
        assert runner.main(NIGHT_ARGV) == 0
    assert len(mock.calls) == 2
    assert mock.calls[0].get_full_url().endswith(runner.EXPIRY_SYNC_PATH)
    assert mock.calls[1].get_full_url().endswith(runner.PURGE_ATTENDANCE_PATH)
    assert mock.calls[0].headers["X-cron-secret"] == "test-secret"
    assert mock.calls[1].headers["X-cron-secret"] == "test-secret"
    for url in (c.get_full_url() for c in mock.calls):
        assert runner.REACTIVATE_DEVICE_ACCESS_PATH not in url


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_main_expiry_success_purge_fails():
    expiry = _success_response({"message": "ok", "run_date": "2026-12-10"})
    mock = _mock_urlopen_factory([expiry, 500])
    with patch("run_expiry_sync.urllib.request.urlopen", mock):
        assert runner.main(NIGHT_ARGV) == 1
    assert len(mock.calls) == 2


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_main_expiry_fails_purge_success():
    purge = _success_response(
        {
            "message": "Old attendance data purged",
            "punches_deleted": 0,
            "raw_logs_deleted": 0,
        }
    )
    mock = _mock_urlopen_factory([500, purge])
    with patch("run_expiry_sync.urllib.request.urlopen", mock):
        assert runner.main(NIGHT_ARGV) == 1
    assert len(mock.calls) == 2


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_main_both_fail():
    mock = _mock_urlopen_factory([500, 401])
    with patch("run_expiry_sync.urllib.request.urlopen", mock):
        assert runner.main(NIGHT_ARGV) == 1
    assert len(mock.calls) == 2


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_main_runs_purge_even_when_expiry_fails():
    mock = _mock_urlopen_factory([500, 500])
    with patch("run_expiry_sync.urllib.request.urlopen", mock):
        runner.main(NIGHT_ARGV)
    assert len(mock.calls) == 2
    assert mock.calls[1].get_full_url().endswith(runner.PURGE_ATTENDANCE_PATH)


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch("run_expiry_sync.execute_purge_attendance", return_value=0)
@patch(
    "run_expiry_sync.execute_expiry_sync",
    side_effect=RuntimeError("must not appear in logs"),
)
def test_main_unexpected_expiry_exception_still_runs_purge(mock_expiry, mock_purge):
    assert runner.main(NIGHT_ARGV) == 1
    mock_expiry.assert_called_once()
    mock_purge.assert_called_once()


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch(
    "run_expiry_sync.execute_purge_attendance",
    side_effect=RuntimeError("must not appear in logs"),
)
@patch("run_expiry_sync.execute_expiry_sync", return_value=0)
def test_main_unexpected_purge_exception_after_expiry_success(mock_expiry, mock_purge):
    assert runner.main(NIGHT_ARGV) == 1
    mock_expiry.assert_called_once()
    mock_purge.assert_called_once()


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch("run_expiry_sync.urllib.request.urlopen")
def test_morning_mode_calls_reactivation_once(mock_urlopen):
    mock_urlopen.return_value = _success_response(
        {
            "message": "Morning device access reactivation completed",
            "run_date": "2026-12-24",
            "members_candidates": 2,
            "members_device_synced": 2,
            "members_disabled_on_device": 0,
            "members_still_enabled_on_device": 2,
        }
    )
    assert runner.main(MORNING_ARGV) == 0
    mock_urlopen.assert_called_once()
    request = mock_urlopen.call_args[0][0]
    assert request.get_full_url() == f"{HTTPS_BASE}{runner.REACTIVATE_DEVICE_ACCESS_PATH}"
    assert request.headers["X-cron-secret"] == "test-secret"


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch("run_expiry_sync.execute_reactivate_device_access", return_value=0)
@patch("run_expiry_sync.execute_purge_attendance")
@patch("run_expiry_sync.execute_expiry_sync")
def test_night_mode_never_calls_morning_reactivation(
    mock_expiry, mock_purge, mock_reactivate
):
    mock_expiry.return_value = 0
    mock_purge.return_value = 0
    assert runner.main(NIGHT_ARGV) == 0
    mock_expiry.assert_called_once()
    mock_purge.assert_called_once()
    mock_reactivate.assert_not_called()


@patch.dict("os.environ", VALID_ENV, clear=True)
@patch("run_expiry_sync.execute_reactivate_device_access", return_value=0)
@patch("run_expiry_sync.execute_purge_attendance")
@patch("run_expiry_sync.execute_expiry_sync")
def test_morning_mode_never_calls_expiry_or_purge(
    mock_expiry, mock_purge, mock_reactivate
):
    assert runner.main(MORNING_ARGV) == 0
    mock_reactivate.assert_called_once()
    mock_expiry.assert_not_called()
    mock_purge.assert_not_called()


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_morning_mode_http_failure_nonzero_exit():
    err = urllib.error.HTTPError(
        url=f"{HTTPS_BASE}{runner.REACTIVATE_DEVICE_ACCESS_PATH}",
        code=500,
        msg="Error",
        hdrs=None,
        fp=io.BytesIO(b'{"detail":"error"}'),
    )
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        assert runner.main(MORNING_ARGV) == 1


@patch.dict("os.environ", VALID_ENV, clear=True)
def test_morning_mode_timeout_nonzero_exit():
    err = urllib.error.URLError("timed out")
    with patch("run_expiry_sync.urllib.request.urlopen", side_effect=err):
        assert runner.main(MORNING_ARGV) == 1


class TestScheduledDispatch:
    def test_resolve_morning_at_0130_utc(self):
        assert runner.resolve_scheduled_execution_mode(_utc(1, 30)) == "morning"

    def test_resolve_night_at_1630_utc(self):
        assert runner.resolve_scheduled_execution_mode(_utc(16, 30)) == "night"

    def test_window_last_minute_morning(self):
        assert runner.resolve_scheduled_execution_mode(_utc(1, 44)) == "morning"

    def test_window_last_minute_night(self):
        assert runner.resolve_scheduled_execution_mode(_utc(16, 44)) == "night"

    def test_hour_one_without_minute_thirty_fails(self):
        with pytest.raises(runner.ConfigError, match="outside permitted UTC windows"):
            runner.resolve_scheduled_execution_mode(_utc(1, 0))

    def test_after_morning_window_fails(self):
        with pytest.raises(runner.ConfigError, match="outside permitted UTC windows"):
            runner.resolve_scheduled_execution_mode(_utc(1, 45))

    def test_after_night_window_fails(self):
        with pytest.raises(runner.ConfigError, match="outside permitted UTC windows"):
            runner.resolve_scheduled_execution_mode(_utc(16, 45))

    def test_before_night_window_fails(self):
        with pytest.raises(runner.ConfigError, match="outside permitted UTC windows"):
            runner.resolve_scheduled_execution_mode(_utc(16, 29))

    @patch.dict("os.environ", VALID_ENV, clear=True)
    @patch("run_expiry_sync.execute_reactivate_device_access", return_value=0)
    @patch("run_expiry_sync.execute_purge_attendance")
    @patch("run_expiry_sync.execute_expiry_sync")
    def test_scheduled_0130_runs_morning_only(self, mock_expiry, mock_purge, mock_reactivate):
        assert runner.main(SCHEDULED_ARGV, now_utc=_utc(1, 30)) == 0
        mock_reactivate.assert_called_once()
        mock_expiry.assert_not_called()
        mock_purge.assert_not_called()

    @patch.dict("os.environ", VALID_ENV, clear=True)
    @patch("run_expiry_sync.execute_reactivate_device_access")
    @patch("run_expiry_sync.execute_purge_attendance", return_value=0)
    @patch("run_expiry_sync.execute_expiry_sync", return_value=0)
    def test_scheduled_1630_runs_night_only(self, mock_expiry, mock_purge, mock_reactivate):
        assert runner.main(SCHEDULED_ARGV, now_utc=_utc(16, 30)) == 0
        mock_expiry.assert_called_once()
        mock_purge.assert_called_once()
        mock_reactivate.assert_not_called()

    @patch.dict("os.environ", VALID_ENV, clear=True)
    @patch("run_expiry_sync.execute_reactivate_device_access")
    @patch("run_expiry_sync.execute_purge_attendance")
    @patch("run_expiry_sync.execute_expiry_sync")
    def test_scheduled_outside_window_no_api_calls(
        self, mock_expiry, mock_purge, mock_reactivate
    ):
        assert runner.main(SCHEDULED_ARGV, now_utc=_utc(12, 0)) == 1
        mock_expiry.assert_not_called()
        mock_purge.assert_not_called()
        mock_reactivate.assert_not_called()

    @patch.dict("os.environ", VALID_ENV, clear=True)
    @patch("run_expiry_sync.execute_reactivate_device_access")
    @patch("run_expiry_sync.execute_purge_attendance")
    @patch("run_expiry_sync.execute_expiry_sync")
    def test_scheduled_delayed_past_window_no_api_calls(
        self, mock_expiry, mock_purge, mock_reactivate
    ):
        assert runner.main(SCHEDULED_ARGV, now_utc=_utc(16, 50)) == 1
        mock_expiry.assert_not_called()
        mock_purge.assert_not_called()
        mock_reactivate.assert_not_called()
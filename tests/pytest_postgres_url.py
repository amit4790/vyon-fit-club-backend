"""Fail-closed helpers for optional PostgreSQL integration tests (never uses DATABASE_URL as fallback)."""

from __future__ import annotations

from urllib.parse import urlparse

import pytest

from core.config import settings

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _normalized_db_name(url: str) -> str:
    parsed = urlparse(url.replace("postgresql+psycopg", "postgresql"))
    path = (parsed.path or "").lstrip("/")
    return path.split("?")[0] or ""


def require_integration_postgres_url() -> str:
    """
    Pytest-only DSN from ``TEST_DATABASE_URL`` (``settings.test_database_url``).

    - Never falls back to ``DATABASE_URL``.
    - Fails if test URL equals runtime ``DATABASE_URL``.
    - Skips when unset (SQLite/unit tests remain the default).
    """
    test_url = (settings.test_database_url or "").strip()
    if not test_url:
        pytest.skip("TEST_DATABASE_URL not set — optional Postgres integration skipped")

    runtime = (settings.database_url or "").strip()
    if runtime and test_url == runtime:
        pytest.fail("TEST_DATABASE_URL must not equal DATABASE_URL (application runtime DSN)")

    prod = (settings.database_url_prod or "").strip()
    if prod and test_url == prod:
        pytest.fail("TEST_DATABASE_URL must not equal DATABASE_URL_PROD")

    name = _normalized_db_name(test_url).lower()
    if name and "test" not in name:
        pytest.fail(
            f"TEST_DATABASE_URL database name {name!r} must contain 'test' "
            "(dedicated integration DB — not application runtime)"
        )

    return test_url


def assert_local_or_explicit_test_host(url: str) -> None:
    """Extra guard when ``PYTEST_REQUIRE_LOCAL_TEST_DB=1`` (optional CI strict mode)."""
    import os

    if os.environ.get("PYTEST_REQUIRE_LOCAL_TEST_DB", "").strip().lower() not in ("1", "true", "yes"):
        return
    host = (urlparse(url.replace("postgresql+psycopg", "postgresql")).hostname or "").lower()
    if host not in _LOCAL_HOSTS:
        pytest.fail(f"PYTEST_REQUIRE_LOCAL_TEST_DB=1 but TEST_DATABASE_URL host is {host!r}")
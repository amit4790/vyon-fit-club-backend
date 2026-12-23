"""Settings load regressions (optional pytest DSN in .env must not break imports)."""

from __future__ import annotations

import pytest

from core.config import Settings


def test_settings_accepts_optional_test_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "TEST_DATABASE_URL",
        "postgresql+psycopg://user:pass@localhost:5432/vyon_membership_test",
    )
    loaded = Settings()
    assert loaded.test_database_url.startswith("postgresql")
    assert loaded.database_url  # runtime URL unchanged (not swapped from TEST_*)


def test_api_runtime_database_url_not_replaced_by_test_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://app:app@localhost:5432/vyonfitclub")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+psycopg://test:test@localhost:5432/vyon_membership_test")
    loaded = Settings()
    assert "vyonfitclub" in loaded.database_url
    assert loaded.test_database_url.endswith("/vyon_membership_test")


def test_settings_accepts_optional_migration_test_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "MIGRATION_TEST_DATABASE_URL",
        "postgresql+psycopg://user:pass@localhost:5432/vyon_migration_test",
    )
    loaded = Settings()
    assert "migration_test" in loaded.migration_test_database_url
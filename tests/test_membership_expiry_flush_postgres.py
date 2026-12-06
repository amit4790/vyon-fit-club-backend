"""
PostgreSQL integration: nightly expiry must flush terminal status before pause resume.

Uses a dedicated temporary schema (never mutates ``public``).

Requirements to run:
  - ``MEMBERSHIP_PG_TEST_URL`` — postgresql URL to a **non-production** database
  - ``MEMBERSHIP_PG_TEST_CONFIRM_DISPOSABLE=yes`` — explicit opt-in

The URL must not match ``DATABASE_URL``, ``DATABASE_URL_PROD``, or the production Neon host.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest
from _pytest.outcomes import Failed
from dotenv import dotenv_values
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from core.membership_lifecycle import STATUS_ACTIVE, STATUS_EXPIRED, STATUS_PAUSED, end_date_for_remaining_days
from database import Base
from models import Invoice, Member, MembershipPlan, MembershipSubscription, User
from scripts.prod_lifecycle_reconciliation.constants import PRODUCTION_DB_HOST
from services.subscription_service import SubscriptionService
from tests.test_phase_1_3_scheduled_sequencing import _member, _plan

# Tables required for nightly expiry / member-98 scenario (FK closure includes ``users`` for ``members``).
_LIFECYCLE_TABLE_NAMES = frozenset(
    {
        User.__tablename__,
        Member.__tablename__,
        MembershipPlan.__tablename__,
        MembershipSubscription.__tablename__,
        Invoice.__tablename__,
    }
)

_SCHEMA_PREFIX = "membership_expiry_test_"


def _pg_lifecycle_tables():
    """Metadata tables in dependency order for isolated schema DDL."""
    return [table for table in Base.metadata.sorted_tables if table.name in _LIFECYCLE_TABLE_NAMES]


def _pg_test_url() -> str:
    return (os.environ.get("MEMBERSHIP_PG_TEST_URL") or "").strip()


def _normalize_url(url: str) -> str:
    return url.strip().rstrip("/")


def _configured_database_urls() -> list[tuple[str, str]]:
    """(source label, normalized URL) for production-related DB URLs from env and backend/.env."""
    keys = ("DATABASE_URL_PROD", "DATABASE_URL")
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for key in keys:
        sources: list[tuple[str, str | None]] = [
            (f"process environment variable {key}", os.environ.get(key)),
        ]
        env_path = Path(__file__).resolve().parents[1] / ".env"
        if env_path.is_file():
            file_env = dotenv_values(env_path)
            sources.append((f"{key} from backend/.env", file_env.get(key)))

        for label, raw in sources:
            candidate = _normalize_url(raw or "")
            if not candidate:
                continue
            dedupe = (key, candidate)
            if dedupe in seen:
                continue
            seen.add(dedupe)
            out.append((label, candidate))
    return out


def _validate_membership_pg_test_url(url: str) -> None:
    if not url.startswith("postgresql"):
        pytest.skip("MEMBERSHIP_PG_TEST_URL must be a postgresql URL")

    host = (urlparse(url).hostname or "").lower()
    if host == PRODUCTION_DB_HOST.lower():
        pytest.fail(
            f"MEMBERSHIP_PG_TEST_URL targets production host {PRODUCTION_DB_HOST!r}; "
            "refusing to run integration tests"
        )

    normalized_test = _normalize_url(url)
    for label, candidate in _configured_database_urls():
        if normalized_test == candidate:
            pytest.fail(f"MEMBERSHIP_PG_TEST_URL must not equal {label}")
        if "DATABASE_URL_PROD" in label:
            candidate_host = (urlparse(candidate).hostname or "").lower()
            if host == candidate_host:
                pytest.fail(
                    "MEMBERSHIP_PG_TEST_URL must not use the same host as DATABASE_URL_PROD"
                )

    confirm = (os.environ.get("MEMBERSHIP_PG_TEST_CONFIRM_DISPOSABLE") or "").strip().lower()
    if confirm not in ("1", "true", "yes"):
        pytest.skip(
            "Set MEMBERSHIP_PG_TEST_CONFIRM_DISPOSABLE=yes to run schema-isolated PostgreSQL tests"
        )


def _create_isolated_pg_session() -> tuple[Session, Engine, str]:
    """Create engine + session bound to a new temporary schema; caller must tear down."""
    url = _pg_test_url()
    _validate_membership_pg_test_url(url)
    schema_name = f"{_SCHEMA_PREFIX}{uuid.uuid4().hex}"

    engine = create_engine(url, poolclass=NullPool)

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema_name}"))

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_connection, connection_record) -> None:  # noqa: ARG001
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema_name}")

    with engine.begin() as conn:
        conn.execute(text(f"SET search_path TO {schema_name}"))
        Base.metadata.create_all(bind=conn, tables=_pg_lifecycle_tables())

    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return SessionLocal(), engine, schema_name


def _drop_isolated_schema(engine: Engine, schema_name: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE"))
    engine.dispose()


@pytest.fixture()
def pg_db() -> Session:
    session, engine, schema_name = _create_isolated_pg_session()
    try:
        yield session
    finally:
        session.close()
        _drop_isolated_schema(engine, schema_name)


@pytest.fixture(autouse=True)
def _stub_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: (0, 0),
    )


def test_pg_lifecycle_tables_include_users_before_members():
    """DDL subset must follow SQLAlchemy FK order (members -> users)."""
    names = [table.name for table in _pg_lifecycle_tables()]
    assert set(names) == set(_LIFECYCLE_TABLE_NAMES)
    assert names.index(User.__tablename__) < names.index(Member.__tablename__)


def test_isolated_pg_fixture_creates_lifecycle_tables_and_partial_index(pg_db: Session):
    """Fixture DDL must include FK dependencies (e.g. users) and the Postgres partial unique index."""
    schema = pg_db.execute(text("SELECT current_schema()")).scalar_one()
    assert schema.startswith(_SCHEMA_PREFIX)

    for table_name in sorted(_LIFECYCLE_TABLE_NAMES):
        pg_db.execute(text(f"SELECT 1 FROM {table_name} LIMIT 0"))

    index_name = pg_db.execute(
        text(
            """
            SELECT indexname
            FROM pg_indexes
            WHERE schemaname = current_schema()
              AND tablename = 'membership_subscriptions'
              AND indexname = 'uq_membership_subscriptions_one_effective_active'
            """
        )
    ).scalar_one_or_none()
    assert index_name == "uq_membership_subscriptions_one_effective_active"


def test_nightly_expiry_flush_order_postgres(pg_db: Session, monkeypatch):
    """Partial unique index on Postgres: predecessor must be expired before pause resume commits."""
    plan = _plan(pg_db)
    member = _member(pg_db, "9420000098")
    run_date = date(2026, 12, 6)
    remaining = 7

    monkeypatch.setattr(
        "services.subscription_service.date",
        type("FixedDate", (), {"today": staticmethod(lambda: run_date)})(),
    )

    pred = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date(2026, 11, 5),
        end_date=date(2026, 12, 4),
        duration_value=30,
        duration_unit="days",
        base_price=1000,
        tax_percent=5,
        tax_amount=50,
        total_amount=1050,
        payment_status="paid",
        status=STATUS_ACTIVE,
    )
    pg_db.add(pred)
    pg_db.flush()
    paused = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date(2026, 8, 4),
        end_date=date(2026, 12, 3),
        duration_value=30,
        duration_unit="days",
        base_price=1000,
        tax_percent=5,
        tax_amount=50,
        total_amount=1050,
        payment_status="paid",
        status=STATUS_PAUSED,
        remaining_days=remaining,
        resume_after_subscription_id=pred.id,
        paused_at=datetime(2026, 11, 27, 7, 11, 18, tzinfo=timezone.utc),
    )
    pg_db.add(paused)
    pg_db.commit()

    SubscriptionService(pg_db).run_nightly_expired_membership_sync()

    pg_db.refresh(pred)
    pg_db.refresh(paused)
    assert pred.status == STATUS_EXPIRED
    assert paused.status == STATUS_ACTIVE
    assert paused.start_date == run_date
    assert paused.end_date == end_date_for_remaining_days(start=run_date, remaining_days=remaining)
    active_count = int(
        pg_db.execute(
            select(func.count(MembershipSubscription.id)).where(
                MembershipSubscription.member_id == member.id,
                MembershipSubscription.status == STATUS_ACTIVE,
            )
        ).scalar_one()
    )
    assert active_count == 1


def test_rejects_production_host_as_pg_test_target():
    prod_like = f"postgresql://user:pass@{PRODUCTION_DB_HOST}/neondb?sslmode=require"
    with pytest.raises(Failed, match="production host"):
        _validate_membership_pg_test_url(prod_like)


def test_rejects_pg_test_url_matching_database_url_env(monkeypatch):
    url = "postgresql://user:pass@disposable-pg.test/vyon_pg_integration"
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(Failed, match="process environment variable DATABASE_URL"):
        _validate_membership_pg_test_url(url)


def test_rejects_pg_test_url_matching_database_url_prod_env(monkeypatch):
    url = "postgresql://user:pass@disposable-pg.test/vyon_pg_integration_prod"
    monkeypatch.setenv("DATABASE_URL_PROD", url)
    with pytest.raises(Failed, match="process environment variable DATABASE_URL_PROD"):
        _validate_membership_pg_test_url(url)


def test_rejects_pg_test_url_sharing_database_url_prod_host_env(monkeypatch):
    host = "disposable-pg.test"
    monkeypatch.setenv(
        "DATABASE_URL_PROD",
        f"postgresql://user:pass@{host}/production_db?sslmode=require",
    )
    test_url = f"postgresql://other:secret@{host}/integration_only?sslmode=require"
    with pytest.raises(Failed, match="same host as DATABASE_URL_PROD"):
        _validate_membership_pg_test_url(test_url)
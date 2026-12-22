"""GMS membership-eligibility batch integration (Broadcast)."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import app
from core.config import settings
from core.gms_broadcast_sso_hmac import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    build_canonical_request,
    current_unix_timestamp,
    generate_request_nonce,
    sign_canonical_request,
)
from core.gms_members_integration_hmac import GMS_MEMBERS_MEMBERSHIP_ELIGIBILITY_PATH
from core.membership_lifecycle import STATUS_CANCELLED, STATUS_PAUSED, STATUS_SCHEDULED
from database import Base, get_db
from models import Member, MembershipPlan, MembershipSubscription
from models.gms_integration_request_nonce import GmsIntegrationRequestNonce
from schemas.gms_members_integration import GmsMembershipEligibilityRequest
from services.gms_members_integration_service import membership_eligibility_for_gms

_TEST_SECRET = "pytest-gms-eligibility-secret-32"
_ELIGIBILITY = GMS_MEMBERS_MEMBERSHIP_ELIGIBILITY_PATH

_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    GmsIntegrationRequestNonce.__table__,
]


@pytest.fixture()
def eligibility_db() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=_TABLES)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def api_client(eligibility_db: Session) -> TestClient:
    def _override_get_db():
        try:
            yield eligibility_db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def integration_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_integration_secret", _TEST_SECRET)
    monkeypatch.setattr(settings, "gms_members_integration_organization_slug", "vyon")
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_request_skew_seconds", 90)


def _signed_post(client: TestClient, payload: dict, *, secret: str = _TEST_SECRET):
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ts = current_unix_timestamp()
    nonce = generate_request_nonce()
    canonical = build_canonical_request(
        method="POST",
        path=_ELIGIBILITY,
        timestamp=ts,
        nonce=nonce,
        raw_body=raw_body,
    )
    signature = sign_canonical_request(canonical, secret=secret)
    return client.post(
        _ELIGIBILITY,
        content=raw_body,
        headers={
            HEADER_TIMESTAMP: ts,
            HEADER_NONCE: nonce,
            HEADER_SIGNATURE: signature,
            "Content-Type": "application/json",
        },
    )


def _plan(db: Session) -> MembershipPlan:
    plan = MembershipPlan(
        name="Basic Monthly",
        duration_months=1,
        family_name="Basic",
        duration_label="1 month",
        duration_days=30,
        base_price=1000,
        tax_percent=5,
        total_price=1050,
        price=1000,
        is_active=True,
    )
    db.add(plan)
    db.flush()
    return plan


def _member(db: Session, mobile: str, *, status: str = "active") -> Member:
    member = Member(
        full_name="Test Member",
        mobile_number=mobile,
        joined_at=date.today(),
        status=status,
    )
    db.add(member)
    db.flush()
    return member


def _subscription(
    db: Session,
    *,
    member_id: int,
    plan_id: int,
    start: date,
    end: date,
    status: str,
    payment_status: str = "pending",
    resume_after: int | None = None,
) -> MembershipSubscription:
    row = MembershipSubscription(
        member_id=member_id,
        plan_id=plan_id,
        start_date=start,
        end_date=end,
        duration_value=30,
        duration_unit="days",
        base_price=1000,
        tax_percent=5,
        tax_amount=50,
        total_amount=1050,
        payment_status=payment_status,
        status=status,
        resume_after_subscription_id=resume_after,
    )
    db.add(row)
    db.flush()
    return row


def test_eligibility_rejects_wrong_slug(integration_settings, api_client: TestClient) -> None:
    res = _signed_post(api_client, {"gms_organization_slug": "other", "member_ids": [1]})
    assert res.status_code == 401


def test_eligibility_rejects_bad_signature(integration_settings, api_client: TestClient) -> None:
    res = _signed_post(
        api_client,
        {"gms_organization_slug": "vyon", "member_ids": [1]},
        secret="wrong",
    )
    assert res.status_code == 401


def test_eligibility_malformed_body_unauthorized(integration_settings, api_client: TestClient) -> None:
    res = _signed_post(api_client, {"gms_organization_slug": "vyon", "member_ids": []})
    assert res.status_code == 401


def test_eligibility_service_effective_and_scheduled_successor(eligibility_db: Session) -> None:
    today = date.today()
    plan = _plan(eligibility_db)
    member = _member(eligibility_db, "94111110001")
    active = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=10),
        end=today + timedelta(days=5),
        status="active",
        payment_status="paid",
    )
    successor = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today + timedelta(days=6),
        end=today + timedelta(days=36),
        status=STATUS_SCHEDULED,
        payment_status="partial",
        resume_after=active.id,
    )
    eligibility_db.commit()

    response = membership_eligibility_for_gms(
        eligibility_db,
        payload=GmsMembershipEligibilityRequest(
            gms_organization_slug="vyon",
            member_ids=[member.id],
        ),
        expected_organization_slug="vyon",
    )
    assert response.not_found_member_ids == []
    assert len(response.members) == 1
    row = response.members[0]
    assert row.member_id == member.id
    assert row.current_membership is not None
    assert row.current_membership.subscription_id == active.id
    assert row.current_membership.payment_status == "paid"
    assert len(row.scheduled_successors) == 1
    assert row.scheduled_successors[0].subscription_id == successor.id
    assert row.scheduled_successors[0].resume_after_subscription_id == active.id
    assert row.scheduled_successors[0].payment_status == "partial"


def test_eligibility_not_found_and_inactive_without_current(eligibility_db: Session) -> None:
    member = _member(eligibility_db, "94111110002", status="inactive")
    eligibility_db.commit()

    response = membership_eligibility_for_gms(
        eligibility_db,
        payload=GmsMembershipEligibilityRequest(
            gms_organization_slug="vyon",
            member_ids=[member.id, 99999],
        ),
        expected_organization_slug="vyon",
    )
    assert response.not_found_member_ids == [99999]
    assert response.members[0].current_membership is None
    assert response.members[0].scheduled_successors == []


def test_eligibility_ignores_cancelled_successor_and_cross_member_link(eligibility_db: Session) -> None:
    today = date.today()
    plan = _plan(eligibility_db)
    member_a = _member(eligibility_db, "94111110003")
    member_b = _member(eligibility_db, "94111110004")
    active_a = _subscription(
        eligibility_db,
        member_id=member_a.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today + timedelta(days=10),
        status="active",
    )
    active_b = _subscription(
        eligibility_db,
        member_id=member_b.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today + timedelta(days=10),
        status="active",
    )
    _subscription(
        eligibility_db,
        member_id=member_a.id,
        plan_id=plan.id,
        start=today + timedelta(days=11),
        end=today + timedelta(days=40),
        status=STATUS_CANCELLED,
        resume_after=active_a.id,
    )
    _subscription(
        eligibility_db,
        member_id=member_b.id,
        plan_id=plan.id,
        start=today + timedelta(days=11),
        end=today + timedelta(days=40),
        status=STATUS_SCHEDULED,
        resume_after=active_a.id,
    )
    eligibility_db.commit()

    response = membership_eligibility_for_gms(
        eligibility_db,
        payload=GmsMembershipEligibilityRequest(
            gms_organization_slug="vyon",
            member_ids=[member_a.id, member_b.id],
        ),
        expected_organization_slug="vyon",
    )
    by_id = {item.member_id: item for item in response.members}
    assert by_id[member_a.id].scheduled_successors == []
    assert by_id[member_b.id].scheduled_successors == []


def test_eligibility_scheduled_behind_paused_queue(eligibility_db: Session) -> None:
    today = date.today()
    plan = _plan(eligibility_db)
    member = _member(eligibility_db, "94111110007")
    active = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today + timedelta(days=10),
        status="active",
        payment_status="paid",
    )
    paused = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today + timedelta(days=11),
        end=today + timedelta(days=40),
        status=STATUS_PAUSED,
        resume_after=active.id,
    )
    scheduled = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today + timedelta(days=41),
        end=today + timedelta(days=70),
        status=STATUS_SCHEDULED,
        payment_status="pending",
        resume_after=paused.id,
    )
    eligibility_db.commit()

    response = membership_eligibility_for_gms(
        eligibility_db,
        payload=GmsMembershipEligibilityRequest(
            gms_organization_slug="vyon",
            member_ids=[member.id],
        ),
        expected_organization_slug="vyon",
    )
    successors = response.members[0].scheduled_successors
    assert len(successors) == 1
    assert successors[0].subscription_id == scheduled.id
    assert successors[0].resume_after_subscription_id == paused.id


def test_eligibility_multiple_scheduled_in_queue_order(eligibility_db: Session) -> None:
    today = date.today()
    plan = _plan(eligibility_db)
    member = _member(eligibility_db, "94111110008")
    active = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=3),
        end=today + timedelta(days=7),
        status="active",
    )
    first = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today + timedelta(days=8),
        end=today + timedelta(days=37),
        status=STATUS_SCHEDULED,
        resume_after=active.id,
    )
    second = _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today + timedelta(days=38),
        end=today + timedelta(days=67),
        status=STATUS_SCHEDULED,
        resume_after=first.id,
    )
    eligibility_db.commit()

    response = membership_eligibility_for_gms(
        eligibility_db,
        payload=GmsMembershipEligibilityRequest(
            gms_organization_slug="vyon",
            member_ids=[member.id],
        ),
        expected_organization_slug="vyon",
    )
    ids = [row.subscription_id for row in response.members[0].scheduled_successors]
    assert ids == [first.id, second.id]
    assert response.members[0].scheduled_successors[1].resume_after_subscription_id == first.id


@pytest.mark.parametrize(
    "member_ids",
    [
        [True],
        [False],
        [1.0],
        [1.5],
        ["1"],
        [0],
        [-1],
        [],
    ],
)
def test_membership_eligibility_request_rejects_invalid_member_ids(member_ids) -> None:
    with pytest.raises(ValidationError):
        GmsMembershipEligibilityRequest.model_validate(
            {"gms_organization_slug": "vyon", "member_ids": member_ids},
        )


def test_membership_eligibility_request_accepts_positive_integers_and_dedupes() -> None:
    payload = GmsMembershipEligibilityRequest.model_validate(
        {"gms_organization_slug": "vyon", "member_ids": [42, 7, 42, 3]},
    )
    assert payload.member_ids == [42, 7, 3]


def test_membership_eligibility_request_rejects_more_than_200_unique_ids() -> None:
    with pytest.raises(ValidationError):
        GmsMembershipEligibilityRequest.model_validate(
            {
                "gms_organization_slug": "vyon",
                "member_ids": list(range(1, 202)),
            },
        )


def test_eligibility_http_rejects_coerced_types_as_unauthorized(
    integration_settings,
    api_client: TestClient,
) -> None:
    res = _signed_post(
        api_client,
        {"gms_organization_slug": "vyon", "member_ids": [1.0]},
    )
    assert res.status_code == 401


def test_eligibility_duplicate_ids_deduped(eligibility_db: Session) -> None:
    member = _member(eligibility_db, "94111110005")
    eligibility_db.commit()
    payload = GmsMembershipEligibilityRequest.model_validate(
        {"gms_organization_slug": "vyon", "member_ids": [member.id, member.id]},
    )
    assert payload.member_ids == [member.id]


def test_eligibility_unknown_payment_status(eligibility_db: Session) -> None:
    today = date.today()
    plan = _plan(eligibility_db)
    member = _member(eligibility_db, "94111110006")
    _subscription(
        eligibility_db,
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=2),
        end=today + timedelta(days=2),
        status="active",
        payment_status="legacy_value",
    )
    eligibility_db.commit()

    response = membership_eligibility_for_gms(
        eligibility_db,
        payload=GmsMembershipEligibilityRequest(
            gms_organization_slug="vyon",
            member_ids=[member.id],
        ),
        expected_organization_slug="vyon",
    )
    assert response.members[0].current_membership is not None
    assert response.members[0].current_membership.payment_status == "unknown"
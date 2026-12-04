"""Public membership pricing API and admin plan route protection."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import app
from database import get_db
from models import MembershipPlan
from services.subscription_service import SubscriptionService

client = TestClient(app)

FORBIDDEN_PUBLIC_OPTION_KEYS = frozenset({"id", "sku", "label", "plan_id", "name"})
PUBLIC_OPTION_KEYS = frozenset(
    {
        "variant",
        "duration_months",
        "duration_label",
        "base_price",
        "tax_percent",
        "tax_amount",
        "total_price",
    }
)
PUBLIC_FAMILY_KEYS = frozenset({"family", "description", "includes", "options"})


@pytest.fixture()
def api_client(db: Session) -> TestClient:
    def _override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _seed_plan(
    db: Session,
    *,
    name: str,
    family_name: str,
    base_price: float,
    tax_percent: float = 5.0,
    is_active: bool = True,
    variant_name: str | None = "3 Months",
    duration_months: int = 3,
    duration_label: str = "3 Months",
    description: str = "Test family description",
    includes_json: str | None = '["Gym access"]',
) -> MembershipPlan:
    base = Decimal(str(base_price))
    tax = Decimal(str(tax_percent))
    tax_amount = (base * tax / Decimal("100")).quantize(Decimal("0.01"))
    total = (base + tax_amount).quantize(Decimal("0.01"))
    plan = MembershipPlan(
        name=name,
        family_name=family_name,
        variant_name=variant_name,
        duration_months=duration_months,
        duration_label=duration_label,
        duration_days=duration_months * 30,
        description=description,
        includes_json=includes_json,
        base_price=float(base),
        tax_percent=float(tax),
        total_price=float(total),
        price=float(total),
        is_active=is_active,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def test_anonymous_get_public_membership_plans_returns_200(api_client: TestClient, db: Session):
    _seed_plan(
        db,
        name="VYON BASIC - 3 Months",
        family_name="VYON BASIC",
        base_price=7000,
    )

    response = api_client.get("/api/public/membership-plans")

    assert response.status_code == 200
    body = response.json()
    assert body["message"] == "Membership plans"
    assert len(body["data"]) == 1
    assert body["data"][0]["family"] == "VYON BASIC"


def test_public_response_follows_schema_and_excludes_internal_fields(
    api_client: TestClient, db: Session
):
    _seed_plan(
        db,
        name="VYON ADVANCE - 6 Months",
        family_name="VYON ADVANCE",
        base_price=15000,
        tax_percent=12.0,
        variant_name="6 Months",
        duration_months=6,
        duration_label="6 Months",
        includes_json='["Group class access"]',
    )

    response = api_client.get("/api/public/membership-plans")
    assert response.status_code == 200
    body = response.json()

    assert set(body.keys()) == {"message", "data"}
    family = body["data"][0]
    assert set(family.keys()) == PUBLIC_FAMILY_KEYS
    option = family["options"][0]
    assert set(option.keys()) == PUBLIC_OPTION_KEYS
    assert not FORBIDDEN_PUBLIC_OPTION_KEYS.intersection(option.keys())

    assert family["description"] == "Test family description"
    assert family["includes"] == ["Group class access"]
    assert option["variant"] == "6 Months"
    assert option["duration_months"] == 6
    assert option["duration_label"] == "6 Months"
    assert option["base_price"] == 15000.0
    assert option["tax_percent"] == 12.0
    assert option["tax_amount"] == pytest.approx(1800.0)
    assert option["total_price"] == pytest.approx(16800.0)


def test_inactive_plans_excluded_from_public_response(api_client: TestClient, db: Session):
    _seed_plan(
        db,
        name="VYON BASIC - Active",
        family_name="VYON BASIC",
        base_price=7000,
        is_active=True,
    )
    _seed_plan(
        db,
        name="VYON BASIC - Retired",
        family_name="VYON BASIC",
        base_price=1,
        is_active=False,
    )

    response = api_client.get("/api/public/membership-plans")
    assert response.status_code == 200

    options = response.json()["data"][0]["options"]
    assert len(options) == 1
    assert options[0]["base_price"] == 7000.0


def test_admin_price_update_reflected_in_public_response(api_client: TestClient, db: Session):
    plan = _seed_plan(
        db,
        name="VYON PRO - Prime",
        family_name="VYON PRO",
        base_price=12000,
        variant_name="Prime",
        duration_months=1,
        duration_label="1 Month",
    )

    first = api_client.get("/api/public/membership-plans")
    assert first.status_code == 200
    assert first.json()["data"][0]["options"][0]["base_price"] == 12000.0

    SubscriptionService(db).update_plan_pricing(
        plan_id=plan.id,
        base_price=12500,
        tax_percent=18.0,
    )

    second = api_client.get("/api/public/membership-plans")
    assert second.status_code == 200
    option = second.json()["data"][0]["options"][0]
    assert option["base_price"] == 12500.0
    assert option["tax_percent"] == 18.0
    assert option["tax_amount"] == pytest.approx(2250.0)
    assert option["total_price"] == pytest.approx(14750.0)


def test_anonymous_cannot_read_admin_plan_catalog():
    response = client.get("/api/admin/plans")
    assert response.status_code == 401


def test_anonymous_cannot_patch_admin_plan_price():
    response = client.patch(
        "/api/admin/plans/1",
        json={"base_price": 9999},
    )
    assert response.status_code == 401
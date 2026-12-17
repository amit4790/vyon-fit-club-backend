"""Anonymous callers must not access admin member/plan APIs."""

from fastapi.testclient import TestClient

from app import app

client = TestClient(app)

MINIMAL_MEMBER_PAYLOAD = {
    "full_name": "Should Not Create",
    "mobile_number": "9999999999",
    "joining_date": "2026-01-01",
    "status": "active",
}


def test_anonymous_cannot_create_member():
    response = client.post("/api/admin/members", json=MINIMAL_MEMBER_PAYLOAD)
    assert response.status_code == 401


def test_anonymous_cannot_read_plan_catalog():
    response = client.get("/api/admin/plans")
    assert response.status_code == 401


def test_anonymous_cannot_assign_subscription():
    response = client.post(
        "/api/admin/members/1/subscriptions",
        json={"plan_id": 1, "start_date": "2026-01-01", "assignment_intent": "new"},
    )
    assert response.status_code == 401


def test_public_enquiry_endpoint_still_unauthenticated():
    response = client.post(
        "/api/public/enquiries",
        json={
            "full_name": "Lead Test",
            "phone_number": "9876543210",
            "intent": "membership",
        },
    )
    assert response.status_code in (200, 201, 422)
    if response.status_code == 422:
        return
    body = response.json()
    assert "enquiry_id" in body or "message" in body
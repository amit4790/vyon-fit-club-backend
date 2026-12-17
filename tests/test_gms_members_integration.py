"""GMS → Vyon trusted member list integration."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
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
from core.gms_members_integration_hmac import GMS_MEMBERS_LIST_PATH
from database import Base, get_db
from models import Member
from models.gms_integration_request_nonce import GmsIntegrationRequestNonce

_TEST_SECRET = "pytest-gms-members-integration-secret-32"
_LIST = GMS_MEMBERS_LIST_PATH

_INTEGRATION_TABLES = [
    Member.__table__,
    GmsIntegrationRequestNonce.__table__,
]


@pytest.fixture()
def integration_db() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=_INTEGRATION_TABLES)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def api_client(integration_db: Session) -> TestClient:
    def _override_get_db():
        try:
            yield integration_db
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


def _signed_post(client: TestClient, payload: dict, *, slug: str = "vyon", secret: str = _TEST_SECRET, timestamp: str | None = None):
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ts = timestamp or current_unix_timestamp()
    nonce = generate_request_nonce()
    canonical = build_canonical_request(
        method="POST",
        path=_LIST,
        timestamp=ts,
        nonce=nonce,
        raw_body=raw_body,
    )
    signature = sign_canonical_request(canonical, secret=secret)
    return client.post(
        _LIST,
        content=raw_body,
        headers={
            HEADER_TIMESTAMP: ts,
            HEADER_NONCE: nonce,
            HEADER_SIGNATURE: signature,
            "Content-Type": "application/json",
        },
    ), nonce, raw_body


def test_members_list_rejects_wrong_org_slug(integration_settings, api_client: TestClient) -> None:
    res, _, _ = _signed_post(api_client, {"gms_organization_slug": "other-gym", "page": 1, "page_size": 10})
    assert res.status_code == 401


def test_members_list_rejects_bad_signature(integration_settings, api_client: TestClient) -> None:
    res, _, _ = _signed_post(
        api_client,
        {"gms_organization_slug": "vyon", "page": 1, "page_size": 10},
        secret="wrong-secret",
    )
    assert res.status_code == 401


def test_members_list_rejects_expired_timestamp(integration_settings, api_client: TestClient) -> None:
    res, _, _ = _signed_post(
        api_client,
        {"gms_organization_slug": "vyon", "page": 1, "page_size": 10},
        timestamp="1",
    )
    assert res.status_code == 401


def test_members_list_rejects_replayed_nonce(integration_settings, api_client: TestClient) -> None:
    payload = {"gms_organization_slug": "vyon", "page": 1, "page_size": 10}
    with patch(
        "services.gms_members_integration_service.MemberService.list_members",
        return_value=([], 0, {}),
    ):
        first, nonce, raw_body = _signed_post(api_client, payload)
        assert first.status_code == 200
        ts = current_unix_timestamp()
        canonical = build_canonical_request(
            method="POST",
            path=_LIST,
            timestamp=ts,
            nonce=nonce,
            raw_body=raw_body,
        )
        signature = sign_canonical_request(canonical, secret=_TEST_SECRET)
        replay = api_client.post(
            _LIST,
            content=raw_body,
            headers={
                HEADER_TIMESTAMP: ts,
                HEADER_NONCE: nonce,
                HEADER_SIGNATURE: signature,
                "Content-Type": "application/json",
            },
        )
        assert replay.status_code == 401


def test_members_list_accepts_valid_hmac(integration_settings, api_client: TestClient) -> None:
    with patch(
        "services.gms_members_integration_service.MemberService.list_members",
        return_value=([], 0, {}),
    ):
        res, _, _ = _signed_post(api_client, {"gms_organization_slug": "vyon", "page": 1, "page_size": 10})
    assert res.status_code == 200
    body = res.json()
    assert body["pagination"]["total_items"] == 0
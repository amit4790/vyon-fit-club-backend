"""Tests for admin Broadcast SSO launch and access via GMS integration."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import app
from core.config import settings
from core.gms_broadcast_sso_hmac import (
    GMS_VYON_BROADCAST_SSO_SIGNING_PATH,
    build_canonical_request,
    sign_canonical_request,
)
from core.roles import UserRole
from core.security import hash_password
from database import Base, get_db
from models import User
from schemas.auth import UserInfo
from services.auth_service import AuthService
from services.gms_vyon_broadcast_sso_client import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    build_signed_broadcast_handoff_request,
    request_broadcast_handoff,
)

_TEST_SECRET = "pytest-gms-vyon-integration-secret-32"
_TEST_GMS_URL = f"https://gms.test{GMS_VYON_BROADCAST_SSO_SIGNING_PATH}"


@pytest.fixture()
def db() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=[User.__table__])
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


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


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "jwt_secret_key", "test-jwt-secret-key-for-broadcast-sso-tests")


@pytest.fixture()
def gms_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_url", _TEST_GMS_URL)
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_integration_secret", _TEST_SECRET)
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_request_timeout_seconds", 5.0)


def _user(
    db: Session,
    *,
    role: str,
    user_id: int | None = None,
    email: str = "staff@test.local",
) -> User:
    user = User(
        id=user_id,
        email=email,
        full_name="Test User",
        password_hash=hash_password("Password123"),
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _auth_headers(user: User) -> dict[str, str]:
    token = AuthService.create_access_token(
        UserInfo(id=str(user.id), name=user.full_name, email=user.email, role=UserRole(user.role))
    )
    return {"Authorization": f"Bearer {token}"}


def test_unauthenticated_rejected(api_client: TestClient) -> None:
    response = api_client.post("/api/admin/broadcast/sso")
    assert response.status_code == 401


def test_trainer_rejected(api_client: TestClient, db: Session, gms_settings: None) -> None:
    trainer = _user(db, role=UserRole.TRAINER.value)
    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(trainer))
    assert response.status_code == 403


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_admin_can_issue_handoff(
    mock_client_cls: MagicMock,
    api_client: TestClient,
    db: Session,
    gms_settings: None,
) -> None:
    admin = _user(db, role=UserRole.ADMIN.value, user_id=7, email="admin@test.local")
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "code": "a" * 32,
        "expires_in": 60,
        "callback_url": "https://broadcast.test/auth/callback",
    }
    mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_response

    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(admin))
    assert response.status_code == 200, response.text


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_super_admin_success(
    mock_client_cls: MagicMock,
    api_client: TestClient,
    db: Session,
    gms_settings: None,
) -> None:
    super_admin = _user(db, role=UserRole.SUPER_ADMIN.value, user_id=42, email="super@test.local")
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "success": True,
        "code": "a" * 32,
        "expires_in": 60,
        "callback_url": "https://broadcast.asyncbiz.com/auth/callback",
    }
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.post.return_value = mock_response
    mock_client_cls.return_value = mock_http

    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(super_admin))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["expires_in"] == 60
    assert body["callback_url"] == "https://broadcast.asyncbiz.com/auth/callback"
    assert len(body["code"]) >= 16

    mock_http.post.assert_called_once()
    call_kwargs = mock_http.post.call_args
    assert call_kwargs[0][0] == _TEST_GMS_URL
    assert call_kwargs[1]["content"] == b'{"vyon_user_id":"42"}'


def test_canonical_signing_and_body_bytes_match() -> None:
    signed = build_signed_broadcast_handoff_request(vyon_user_id="42", secret=_TEST_SECRET)
    assert signed.raw_body == b'{"vyon_user_id":"42"}'

    expected_canonical = build_canonical_request(
        method="POST",
        path=GMS_VYON_BROADCAST_SSO_SIGNING_PATH,
        timestamp=signed.timestamp,
        nonce=signed.nonce,
        raw_body=signed.raw_body,
    )
    assert signed.canonical == expected_canonical
    assert signed.signature == sign_canonical_request(expected_canonical, secret=_TEST_SECRET)


def test_missing_configuration_returns_503(api_client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_url", "")
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_integration_secret", "")
    super_admin = _user(db, role=UserRole.SUPER_ADMIN.value)
    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(super_admin))
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"].lower()


@pytest.mark.parametrize(
    "invalid_url",
    [
        f"http://gms.test{GMS_VYON_BROADCAST_SSO_SIGNING_PATH}",
        f"https://{GMS_VYON_BROADCAST_SSO_SIGNING_PATH}",
        _TEST_GMS_URL + "?x=1",
        _TEST_GMS_URL + "#frag",
        f"https://user:pass@gms.test{GMS_VYON_BROADCAST_SSO_SIGNING_PATH}",
        f"https://gms.test/api/integrations/vyon/sso/broadcast/",
        f"https://gms.test:abc{GMS_VYON_BROADCAST_SSO_SIGNING_PATH}",
        f"https://gms.test:99999{GMS_VYON_BROADCAST_SSO_SIGNING_PATH}",
    ],
)
def test_invalid_gms_url_returns_503(
    api_client: TestClient,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    invalid_url: str,
) -> None:
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_url", invalid_url)
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_integration_secret", _TEST_SECRET)
    monkeypatch.setattr(settings, "gms_vyon_broadcast_sso_request_timeout_seconds", 5.0)
    super_admin = _user(db, role=UserRole.SUPER_ADMIN.value)
    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(super_admin))
    assert response.status_code == 503


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_outgoing_http_request_hmac_headers_and_body(
    mock_client_cls: MagicMock,
    gms_settings: None,
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "success": True,
        "code": "handoff-code-token-value",
        "expires_in": 60,
        "callback_url": "https://broadcast.test/auth/callback",
    }
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.post.return_value = mock_response
    mock_client_cls.return_value = mock_http

    request_broadcast_handoff(vyon_user_id="42")

    mock_http.post.assert_called_once()
    call_args, call_kwargs = mock_http.post.call_args
    assert call_args[0] == _TEST_GMS_URL

    headers = call_kwargs["headers"]
    body = call_kwargs["content"]
    assert isinstance(body, bytes)
    assert body == b'{"vyon_user_id":"42"}'

    timestamp = headers.get(HEADER_TIMESTAMP)
    nonce = headers.get(HEADER_NONCE)
    signature = headers.get(HEADER_SIGNATURE)
    assert timestamp and str(timestamp).strip()
    assert nonce and str(nonce).strip()
    assert signature and str(signature).strip()

    canonical = build_canonical_request(
        method="POST",
        path=GMS_VYON_BROADCAST_SSO_SIGNING_PATH,
        timestamp=str(timestamp),
        nonce=str(nonce),
        raw_body=body,
    )
    expected_signature = sign_canonical_request(canonical, secret=_TEST_SECRET)
    assert signature == expected_signature


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_gms_auth_failure_returns_502(
    mock_client_cls: MagicMock,
    api_client: TestClient,
    db: Session,
    gms_settings: None,
) -> None:
    super_admin = _user(db, role=UserRole.SUPER_ADMIN.value)
    mock_response = MagicMock()
    mock_response.status_code = 401
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.post.return_value = mock_response
    mock_client_cls.return_value = mock_http

    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(super_admin))
    assert response.status_code == 502


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_gms_timeout_returns_502(
    mock_client_cls: MagicMock,
    api_client: TestClient,
    db: Session,
    gms_settings: None,
) -> None:
    super_admin = _user(db, role=UserRole.SUPER_ADMIN.value)
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.post.side_effect = httpx.TimeoutException("timed out")
    mock_client_cls.return_value = mock_http

    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(super_admin))
    assert response.status_code == 502


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_gms_network_failure_returns_502(
    mock_client_cls: MagicMock,
    api_client: TestClient,
    db: Session,
    gms_settings: None,
) -> None:
    super_admin = _user(db, role=UserRole.SUPER_ADMIN.value)
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.post.side_effect = httpx.ConnectError("connection refused")
    mock_client_cls.return_value = mock_http

    response = api_client.post("/api/admin/broadcast/sso", headers=_auth_headers(super_admin))
    assert response.status_code == 502


@patch("services.gms_vyon_broadcast_sso_client.httpx.Client")
def test_client_preserves_handoff_contract(
    mock_client_cls: MagicMock,
    gms_settings: None,
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "success": True,
        "code": "handoff-code-token-value",
        "expires_in": 60,
        "callback_url": "https://broadcast.test/auth/callback",
    }
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.post.return_value = mock_response
    mock_client_cls.return_value = mock_http

    result = request_broadcast_handoff(vyon_user_id="7")
    assert result.code == "handoff-code-token-value"
    assert result.expires_in == 60
    assert result.callback_url == "https://broadcast.test/auth/callback"
    assert result.success is True
"""GMS → Vyon invoice PDF integration (not executed by agent)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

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
from core.gms_members_integration_hmac import GMS_INVOICE_PDF_PATH
from database import Base, get_db
from models import Member
from models.gms_integration_request_nonce import GmsIntegrationRequestNonce

_TEST_SECRET = "pytest-gms-invoice-pdf-secret-32chars"
_PATH = GMS_INVOICE_PDF_PATH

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


def _signed_post(client: TestClient, payload: dict):
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ts = current_unix_timestamp()
    nonce = generate_request_nonce()
    canonical = build_canonical_request(
        method="POST",
        path=_PATH,
        timestamp=ts,
        nonce=nonce,
        raw_body=raw_body,
    )
    signature = sign_canonical_request(canonical, secret=_TEST_SECRET)
    return client.post(
        _PATH,
        content=raw_body,
        headers={
            HEADER_TIMESTAMP: ts,
            HEADER_NONCE: nonce,
            HEADER_SIGNATURE: signature,
            "Content-Type": "application/json",
        },
    )


def _payload(**overrides):
    base = {
        "gms_organization_slug": "vyon",
        "invoice_id": 1,
        "member_id": 2,
        "subscription_id": 3,
    }
    base.update(overrides)
    return base


def test_invoice_pdf_rejects_wrong_slug(integration_settings, api_client: TestClient) -> None:
    res = _signed_post(api_client, _payload(gms_organization_slug="other"))
    assert res.status_code == 401


def test_invoice_pdf_returns_pdf_bytes(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "inv.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        instance = Svc.return_value
        instance.get_invoice_pdf_path.return_value = pdf_file
        instance.repo.get_invoice_by_id.return_value = FakeInvoice()
        res = _signed_post(api_client, _payload())

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/pdf")
    assert res.content.startswith(b"%PDF-")


def test_invoice_pdf_member_mismatch_unauthorized(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "inv.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")

    class FakeInvoice:
        id = 1
        member_id = 99
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        instance = Svc.return_value
        instance.get_invoice_pdf_path.return_value = pdf_file
        instance.repo.get_invoice_by_id.return_value = FakeInvoice()
        res = _signed_post(api_client, _payload(member_id=2))

    assert res.status_code == 401
    Svc.return_value.get_invoice_pdf_path.assert_not_called()


def test_invoice_pdf_subscription_mismatch_skips_pdf_path(integration_settings, api_client: TestClient) -> None:
    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 99
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = FakeInvoice()
        Svc.return_value.get_invoice_pdf_path = MagicMock()
        res = _signed_post(api_client, _payload(subscription_id=3))

    assert res.status_code == 401
    Svc.return_value.get_invoice_pdf_path.assert_not_called()


def test_invoice_pdf_rejects_bad_signature(integration_settings, api_client: TestClient) -> None:
    raw_body = json.dumps(_payload(), separators=(",", ":")).encode("utf-8")
    res = api_client.post(
        _PATH,
        content=raw_body,
        headers={
            HEADER_TIMESTAMP: current_unix_timestamp(),
            HEADER_NONCE: generate_request_nonce(),
            HEADER_SIGNATURE: "deadbeef",
            "Content-Type": "application/json",
        },
    )
    assert res.status_code == 401


def test_invoice_pdf_rejects_invalid_pdf_bytes(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "inv.pdf"
    pdf_file.write_bytes(b"not-pdf")

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        instance = Svc.return_value
        instance.repo.get_invoice_by_id.return_value = FakeInvoice()
        instance.get_invoice_pdf_path.return_value = pdf_file
        res = _signed_post(api_client, _payload())

    assert res.status_code == 404


def test_invoice_pdf_rejects_expired_timestamp(integration_settings, api_client: TestClient) -> None:
    res, _, _ = _signed_post_with_ts(api_client, _payload(), timestamp="1")
    assert res.status_code == 401


def test_invoice_pdf_rejects_future_timestamp(integration_settings, api_client: TestClient) -> None:
    import time

    future = str(int(time.time()) + 999_999)
    res, _, _ = _signed_post_with_ts(api_client, _payload(), timestamp=future)
    assert res.status_code == 401


def test_invoice_pdf_rejects_replayed_nonce(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "inv.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = FakeInvoice()
        Svc.return_value.get_invoice_pdf_path.return_value = pdf_file
        first, nonce, raw_body = _signed_post_with_ts(api_client, _payload())
        assert first.status_code == 200
        ts = current_unix_timestamp()
        canonical = build_canonical_request(
            method="POST",
            path=_PATH,
            timestamp=ts,
            nonce=nonce,
            raw_body=raw_body,
        )
        signature = sign_canonical_request(canonical, secret=_TEST_SECRET)
        replay = api_client.post(
            _PATH,
            content=raw_body,
            headers={
                HEADER_TIMESTAMP: ts,
                HEADER_NONCE: nonce,
                HEADER_SIGNATURE: signature,
                "Content-Type": "application/json",
            },
        )
    assert replay.status_code == 401


def test_invoice_pdf_missing_invoice_returns_404(integration_settings, api_client: TestClient) -> None:
    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = None
        Svc.return_value.get_invoice_pdf_path = MagicMock()
        res = _signed_post(api_client, _payload(invoice_id=404))
    assert res.status_code == 404
    Svc.return_value.get_invoice_pdf_path.assert_not_called()


def test_invoice_pdf_missing_file_returns_404(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    missing = tmp_path / "missing.pdf"

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = FakeInvoice()
        Svc.return_value.get_invoice_pdf_path.return_value = missing
        res = _signed_post(api_client, _payload())

    assert res.status_code == 404
    assert "path" not in res.text.lower()


def test_invoice_pdf_unreadable_file_returns_404(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "locked.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = FakeInvoice()
        Svc.return_value.get_invoice_pdf_path.return_value = pdf_file
        with patch.object(Path, "read_bytes", side_effect=OSError("permission denied")):
            with patch.object(Path, "is_file", return_value=True):
                with patch.object(Path, "stat", return_value=MagicMock(st_size=len(b"%PDF-1.4"))):
                    res = _signed_post(api_client, _payload())

    assert res.status_code == 404


def test_invoice_pdf_disappears_between_stat_and_read(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "race.pdf"

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = FakeInvoice()
        Svc.return_value.get_invoice_pdf_path.return_value = pdf_file
        with patch.object(Path, "is_file", return_value=True):
            with patch.object(Path, "stat", return_value=MagicMock(st_size=9)):
                with patch.object(Path, "read_bytes", side_effect=FileNotFoundError("gone")):
                    res = _signed_post(api_client, _payload())

    assert res.status_code == 404


def test_invoice_pdf_oversized_rejected_before_read(integration_settings, api_client: TestClient, tmp_path: Path) -> None:
    pdf_file = tmp_path / "big.pdf"

    class FakeInvoice:
        id = 1
        member_id = 2
        subscription_id = 3
        invoice_number = "INV-1"

    oversize = 10 * 1024 * 1024 + 1
    with patch("services.gms_invoice_pdf_integration_service.InvoiceService") as Svc:
        Svc.return_value.repo.get_invoice_by_id.return_value = FakeInvoice()
        Svc.return_value.get_invoice_pdf_path.return_value = pdf_file
        with patch.object(Path, "is_file", return_value=True):
            with patch.object(Path, "stat", return_value=MagicMock(st_size=oversize)):
                with patch.object(Path, "read_bytes") as read_mock:
                    res = _signed_post(api_client, _payload())
    read_mock.assert_not_called()
    assert res.status_code == 404


def _signed_post_with_ts(client: TestClient, payload: dict, *, timestamp: str | None = None):
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ts = timestamp or current_unix_timestamp()
    nonce = generate_request_nonce()
    canonical = build_canonical_request(
        method="POST",
        path=_PATH,
        timestamp=ts,
        nonce=nonce,
        raw_body=raw_body,
    )
    signature = sign_canonical_request(canonical, secret=_TEST_SECRET)
    response = client.post(
        _PATH,
        content=raw_body,
        headers={
            HEADER_TIMESTAMP: ts,
            HEADER_NONCE: nonce,
            HEADER_SIGNATURE: signature,
            "Content-Type": "application/json",
        },
    )
    return response, nonce, raw_body
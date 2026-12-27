"""Invoice WhatsApp opt-in v2 staging boundaries (GMS consent contract; not executed in CI agent)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import (
    InvoiceWhatsappIntentPayloadError,
    PAYLOAD_SCHEMA_VERSION_V1,
    PAYLOAD_SCHEMA_VERSION_V2,
    utility_consent_idempotency_key_for_invoice,
    validate_invoice_whatsapp_intent_payload,
)
from business_outbox.writer import BusinessOutboxWriter
from core.config import settings
from database import Base
from models import BusinessOutboxEvent, InvoiceWhatsappDeliveryIntent, Member
from services.invoice_whatsapp_intent_service import (
    InvoiceWhatsappIntentError,
    invoice_whatsapp_idempotency_key,
    stage_invoice_whatsapp_delivery_intent,
)
from services.invoice_whatsapp_outbox_service import InvoiceWhatsappOutboxStagingError
from services.invoice_whatsapp_outbox_service import outbox_event_id_for_idempotency_key
from tests.test_w3_vyon_outbox_staging import _ORG, _TABLES, _seed_invoice


@pytest.fixture()
def w3_db(monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=_TABLES)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def test_no_checkbox_no_intent_or_outbox(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    result = stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=False,
    )
    assert result is None
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0


def test_explicit_opt_in_stages_v2_trusted_evidence(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent = stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert intent is not None
    row = w3_db.execute(
        select(BusinessOutboxEvent).where(
            BusinessOutboxEvent.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value
        )
    ).scalar_one()
    payload = validate_invoice_whatsapp_intent_payload(row.payload)
    assert payload["schema_version"] == PAYLOAD_SCHEMA_VERSION_V2
    assert payload["invoice_id"] == invoice.id
    assert payload["member_id"] == invoice.member_id
    assert payload["subscription_id"] == sub.id
    assert payload["invoice_whatsapp_opt_in"] is True
    assert payload["utility_consent_idempotency_key"] == utility_consent_idempotency_key_for_invoice(
        invoice.id
    )
    assert payload["consent_provenance"] == "vyon_payment_capture_checkbox"


def test_invalid_indian_mobile_leading_digit_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = "5123456789"
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError, match="member_phone"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0


def test_valid_international_e164_staging(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = "+14155552671"
    w3_db.flush()
    stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    payload = validate_invoice_whatsapp_intent_payload(row.payload)
    assert payload["phone_e164"] == "+14155552671"


def test_phone_fallback_when_mobile_empty_uses_phone_field(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = ""
    member.phone = "9876543210"
    w3_db.flush()
    stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    payload = validate_invoice_whatsapp_intent_payload(w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload)
    assert payload["phone_e164"] == "+919876543210"


def test_whitespace_mobile_number_does_not_fall_back_to_phone(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = "   "
    member.phone = "9876543210"
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError, match="member_phone"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0


def test_both_phone_fields_empty_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = " "
    member.phone = None
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError, match="member_phone"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def test_invalid_mobile_does_not_fall_back_to_phone(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = "5123456789"
    member.phone = "9876543210"
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError, match="member_phone"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def test_invoice_identity_mismatch_rejected(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    with pytest.raises(InvoiceWhatsappIntentError, match="association_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id + 999,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def test_replay_unchanged_preserves_full_v2_payload(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    kwargs = dict(
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    first_row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    first_payload = dict(first_row.payload)
    stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1
    second_payload = dict(w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload)
    assert second_payload == first_payload


def test_replay_preserves_original_phone_when_member_changes(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = "9876543210"
    w3_db.flush()
    kwargs = dict(
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    original_phone = validate_invoice_whatsapp_intent_payload(
        w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload
    )["phone_e164"]
    assert original_phone == "+919876543210"
    member.mobile_number = "9123456789"
    w3_db.flush()
    stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    replay_phone = validate_invoice_whatsapp_intent_payload(
        w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload
    )["phone_e164"]
    assert replay_phone == original_phone
    assert replay_phone == "+919876543210"


def test_intent_without_outbox_fails_closed_on_replay(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    org_id = UUID(_ORG)
    intent = InvoiceWhatsappDeliveryIntent(
        organization_id=org_id,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        idempotency_key=invoice_whatsapp_idempotency_key(invoice.id),
        state="pending",
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
    )
    w3_db.add(intent)
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError, match="outbox_missing"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def _stage_manual_outbox(
    w3_db: Session,
    *,
    intent: InvoiceWhatsappDeliveryIntent,
    subscription_id: int,
    payload: dict,
    org_id: UUID,
    event_id: UUID | None = None,
) -> dict:
    from business_outbox.envelope import BusinessEventEnvelope, SCHEMA_VERSION

    event_id = event_id or outbox_event_id_for_idempotency_key(intent.idempotency_key)
    envelope = BusinessEventEnvelope(
        event_id=event_id,
        event_type=BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED,
        schema_version=SCHEMA_VERSION,
        organization_id=org_id,
        business_system="vyon",
        aggregate_type="invoice_whatsapp_delivery_intent",
        aggregate_id=str(intent.id),
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        organization_timezone="Asia/Kolkata",
        correlation_id=event_id,
        payload=payload,
    )
    BusinessOutboxWriter(w3_db).stage(envelope)
    w3_db.flush()
    return dict(payload)


def test_legacy_v1_minimal_outbox_replay_preserves_payload_exactly(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    org_id = UUID(_ORG)
    intent = InvoiceWhatsappDeliveryIntent(
        organization_id=org_id,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        idempotency_key=invoice_whatsapp_idempotency_key(invoice.id),
        state="pending",
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
    )
    w3_db.add(intent)
    w3_db.flush()
    v1_payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V1,
        "intent_id": intent.id,
        "invoice_id": invoice.id,
        "subscription_id": sub.id,
        "idempotency_key": intent.idempotency_key,
    }
    before = _stage_manual_outbox(
        w3_db, intent=intent, subscription_id=sub.id, payload=v1_payload, org_id=org_id
    )
    stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    after = dict(w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload)
    assert after == before
    assert after["schema_version"] == PAYLOAD_SCHEMA_VERSION_V1
    assert "membership_message_class" not in after


def test_legacy_v1_with_membership_class_replay_unchanged(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    org_id = UUID(_ORG)
    intent = InvoiceWhatsappDeliveryIntent(
        organization_id=org_id,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        idempotency_key=invoice_whatsapp_idempotency_key(invoice.id),
        state="pending",
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
    )
    w3_db.add(intent)
    w3_db.flush()
    v1_payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V1,
        "intent_id": intent.id,
        "invoice_id": invoice.id,
        "subscription_id": sub.id,
        "idempotency_key": intent.idempotency_key,
        "membership_message_class": "welcome",
    }
    before = _stage_manual_outbox(
        w3_db, intent=intent, subscription_id=sub.id, payload=v1_payload, org_id=org_id
    )
    stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    after = dict(w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload)
    assert after == before


def test_v2_replay_without_consent_provenance_preserves_original(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    org_id = UUID(_ORG)
    intent = InvoiceWhatsappDeliveryIntent(
        organization_id=org_id,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        idempotency_key=invoice_whatsapp_idempotency_key(invoice.id),
        state="pending",
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
    )
    w3_db.add(intent)
    w3_db.flush()
    v2_payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V2,
        "intent_id": intent.id,
        "invoice_id": invoice.id,
        "subscription_id": sub.id,
        "member_id": invoice.member_id,
        "phone_e164": "+919876543210",
        "idempotency_key": intent.idempotency_key,
        "utility_consent_idempotency_key": utility_consent_idempotency_key_for_invoice(invoice.id),
        "invoice_whatsapp_opt_in": True,
    }
    validate_invoice_whatsapp_intent_payload(v2_payload)
    before = _stage_manual_outbox(
        w3_db, intent=intent, subscription_id=sub.id, payload=v2_payload, org_id=org_id
    )
    assert "consent_provenance" not in before
    stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    after = dict(w3_db.execute(select(BusinessOutboxEvent)).scalar_one().payload)
    assert after == before
    assert "consent_provenance" not in after


def _intent_fixture(w3_db: Session, sub, invoice) -> tuple[InvoiceWhatsappDeliveryIntent, UUID]:
    org_id = UUID(_ORG)
    intent = InvoiceWhatsappDeliveryIntent(
        organization_id=org_id,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        idempotency_key=invoice_whatsapp_idempotency_key(invoice.id),
        state="pending",
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
    )
    w3_db.add(intent)
    w3_db.flush()
    return intent, org_id


def _v1_replay_payload(intent: InvoiceWhatsappDeliveryIntent, sub, invoice) -> dict:
    return {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V1,
        "intent_id": intent.id,
        "invoice_id": invoice.id,
        "subscription_id": sub.id,
        "idempotency_key": intent.idempotency_key,
    }


def _intent_with_valid_v1_outbox(w3_db: Session, sub, invoice) -> tuple[InvoiceWhatsappDeliveryIntent, dict]:
    intent, org_id = _intent_fixture(w3_db, sub, invoice)
    payload = _v1_replay_payload(intent, sub, invoice)
    _stage_manual_outbox(w3_db, intent=intent, subscription_id=sub.id, payload=payload, org_id=org_id)
    return intent, payload


def _assert_replay_fails_without_outbox_side_effects(
    w3_db: Session,
    *,
    sub,
    invoice,
    error_match: str,
) -> None:
    with pytest.raises(InvoiceWhatsappOutboxStagingError, match=error_match):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_replay_outbox_event_type_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.event_type = "membership_welcome_projection_staged"
    w3_db.flush()
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="event_type_mismatch"
    )
    assert (
        w3_db.execute(select(BusinessOutboxEvent)).scalar_one().event_type
        == "membership_welcome_projection_staged"
    )


def test_replay_outbox_identity_lookup_ambiguous_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, org_id = _intent_fixture(w3_db, sub, invoice)
    payload = _v1_replay_payload(intent, sub, invoice)
    deterministic_id = outbox_event_id_for_idempotency_key(intent.idempotency_key)
    alt_id_a = uuid4()
    alt_id_b = uuid4()
    assert deterministic_id not in {alt_id_a, alt_id_b} and alt_id_a != alt_id_b
    _stage_manual_outbox(
        w3_db,
        intent=intent,
        subscription_id=sub.id,
        payload=payload,
        org_id=org_id,
        event_id=alt_id_a,
    )
    _stage_manual_outbox(
        w3_db,
        intent=intent,
        subscription_id=sub.id,
        payload=payload,
        org_id=org_id,
        event_id=alt_id_b,
    )
    rows_before = w3_db.execute(select(BusinessOutboxEvent).order_by(BusinessOutboxEvent.id)).scalars().all()
    snapshot = [(row.event_id, row.aggregate_id, dict(row.payload)) for row in rows_before]
    assert len(snapshot) == 2

    with pytest.raises(InvoiceWhatsappOutboxStagingError, match="identity_lookup_ambiguous"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )

    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 2
    rows_after = w3_db.execute(select(BusinessOutboxEvent).order_by(BusinessOutboxEvent.id)).scalars().all()
    assert [(row.event_id, row.aggregate_id, dict(row.payload)) for row in rows_after] == snapshot


def test_replay_outbox_event_id_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, _payload = _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    corrupted_event_id = uuid4()
    row.event_id = corrupted_event_id
    w3_db.flush()
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="event_id_mismatch"
    )
    assert w3_db.execute(select(BusinessOutboxEvent)).scalar_one().event_id == corrupted_event_id


def test_replay_outbox_organization_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, org_id = _intent_fixture(w3_db, sub, invoice)
    payload = _v1_replay_payload(intent, sub, invoice)
    wrong_org = uuid4()
    assert wrong_org != org_id
    _stage_manual_outbox(
        w3_db, intent=intent, subscription_id=sub.id, payload=payload, org_id=wrong_org
    )
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    assert row.organization_id == wrong_org
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="organization_mismatch"
    )
    assert w3_db.execute(select(BusinessOutboxEvent)).scalar_one().organization_id == wrong_org


def test_replay_outbox_business_system_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.business_system = "gms"
    w3_db.flush()
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="business_system_mismatch"
    )
    assert w3_db.execute(select(BusinessOutboxEvent)).scalar_one().business_system == "gms"


def test_replay_outbox_aggregate_id_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, _payload = _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.aggregate_id = str(intent.id + 999)
    w3_db.flush()
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="aggregate_id_mismatch"
    )
    assert w3_db.execute(select(BusinessOutboxEvent)).scalar_one().aggregate_id == str(intent.id + 999)


def test_replay_outbox_correlation_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.correlation_id = uuid4()
    w3_db.flush()
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="correlation_mismatch"
    )
    assert w3_db.execute(select(BusinessOutboxEvent)).scalar_one().correlation_id == row.correlation_id


def test_replay_outbox_timezone_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.organization_timezone = "UTC"
    w3_db.flush()
    _assert_replay_fails_without_outbox_side_effects(
        w3_db, sub=sub, invoice=invoice, error_match="timezone_mismatch"
    )
    assert w3_db.execute(select(BusinessOutboxEvent)).scalar_one().organization_timezone == "UTC"


def test_replay_valid_stored_envelope_preserves_occurred_at_and_payload(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, before_payload = _intent_with_valid_v1_outbox(w3_db, sub, invoice)
    row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    occurred_before = row.occurred_at
    stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    after_row = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    assert after_row.occurred_at == occurred_before
    assert dict(after_row.payload) == before_payload
    assert after_row.organization_id == intent.organization_id
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_replay_intent_id_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, org_id = _intent_fixture(w3_db, sub, invoice)
    bad = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V1,
        "intent_id": intent.id + 999,
        "invoice_id": invoice.id,
        "subscription_id": sub.id,
        "idempotency_key": intent.idempotency_key,
    }
    _stage_manual_outbox(w3_db, intent=intent, subscription_id=sub.id, payload=bad, org_id=org_id)
    with pytest.raises(InvoiceWhatsappOutboxStagingError, match="intent_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_replay_subscription_id_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, org_id = _intent_fixture(w3_db, sub, invoice)
    bad = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V1,
        "intent_id": intent.id,
        "invoice_id": invoice.id,
        "subscription_id": sub.id + 999,
        "idempotency_key": intent.idempotency_key,
    }
    _stage_manual_outbox(w3_db, intent=intent, subscription_id=sub.id, payload=bad, org_id=org_id)
    with pytest.raises(InvoiceWhatsappOutboxStagingError, match="subscription_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_replay_member_id_mismatch_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent, org_id = _intent_fixture(w3_db, sub, invoice)
    bad = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_V2,
        "intent_id": intent.id,
        "invoice_id": invoice.id,
        "subscription_id": sub.id,
        "member_id": invoice.member_id + 999,
        "phone_e164": "+919876543210",
        "idempotency_key": intent.idempotency_key,
        "utility_consent_idempotency_key": utility_consent_idempotency_key_for_invoice(invoice.id),
        "invoice_whatsapp_opt_in": True,
    }
    validate_invoice_whatsapp_intent_payload(bad)
    _stage_manual_outbox(w3_db, intent=intent, subscription_id=sub.id, payload=bad, org_id=org_id)
    with pytest.raises(InvoiceWhatsappOutboxStagingError, match="member_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_historical_replay_without_checkbox_does_not_fabricate_consent(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    invoice.status = "paid"
    w3_db.commit()
    assert (
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=False,
        )
        is None
    )
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
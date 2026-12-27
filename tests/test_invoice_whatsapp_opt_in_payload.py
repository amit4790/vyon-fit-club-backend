"""Invoice WhatsApp opt-in payload schema v2 (not executed)."""

from __future__ import annotations

import pytest

from business_outbox.invoice_whatsapp_intent_payload import (
    InvoiceWhatsappIntentPayloadError,
    build_invoice_whatsapp_intent_payload,
    validate_invoice_whatsapp_intent_payload,
)


def test_build_v2_payload_includes_consent_evidence() -> None:
    payload = build_invoice_whatsapp_intent_payload(
        intent_id=3,
        invoice_id=849,
        subscription_id=10,
        member_id=7,
        phone_e164="+918800240055",
        idempotency_key="vyon:invoice:849",
        membership_message_class="welcome",
    )
    assert payload["schema_version"] == 2
    assert payload["invoice_whatsapp_opt_in"] is True
    assert payload["utility_consent_idempotency_key"] == "vyon:invoice:849:utility_opt_in"
    assert payload["member_id"] == 7
    assert payload["consent_provenance"] == "vyon_payment_capture_checkbox"


def test_v1_payload_still_validates() -> None:
    validate_invoice_whatsapp_intent_payload(
        {
            "schema_version": 1,
            "intent_id": 1,
            "invoice_id": 2,
            "subscription_id": 3,
            "idempotency_key": "vyon:invoice:2",
        }
    )


def test_v2_requires_explicit_opt_in() -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError):
        validate_invoice_whatsapp_intent_payload(
            {
                "schema_version": 2,
                "intent_id": 1,
                "invoice_id": 2,
                "subscription_id": 3,
                "member_id": 4,
                "phone_e164": "+919876543210",
                "idempotency_key": "vyon:invoice:2",
                "utility_consent_idempotency_key": "vyon:invoice:2:utility_opt_in",
                "invoice_whatsapp_opt_in": False,
            }
        )
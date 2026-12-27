"""Invoice WhatsApp opt-in payload schema v2 (not executed)."""

from __future__ import annotations

import pytest

from business_outbox.invoice_whatsapp_intent_payload import (
    InvoiceWhatsappIntentPayloadError,
    build_invoice_whatsapp_intent_payload,
    validate_invoice_whatsapp_intent_payload,
)
from core.phone_e164 import normalize_phone_e164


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


def test_v2_rejects_invalid_phone_e164() -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError, match="phone_e164"):
        validate_invoice_whatsapp_intent_payload(
            {
                "schema_version": 2,
                "intent_id": 1,
                "invoice_id": 2,
                "subscription_id": 3,
                "member_id": 4,
                "phone_e164": "919876543210",
                "idempotency_key": "vyon:invoice:2",
                "utility_consent_idempotency_key": "vyon:invoice:2:utility_opt_in",
                "invoice_whatsapp_opt_in": True,
            }
        )


def test_v2_utility_consent_key_must_match_invoice() -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError, match="utility_consent_idempotency_key_mismatch"):
        validate_invoice_whatsapp_intent_payload(
            {
                "schema_version": 2,
                "intent_id": 1,
                "invoice_id": 2,
                "subscription_id": 3,
                "member_id": 4,
                "phone_e164": "+919876543210",
                "idempotency_key": "vyon:invoice:2",
                "utility_consent_idempotency_key": "vyon:invoice:99:utility_opt_in",
                "invoice_whatsapp_opt_in": True,
            }
        )


def test_v2_invalid_consent_provenance_rejected() -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError, match="consent_provenance"):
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
                "invoice_whatsapp_opt_in": True,
                "consent_provenance": "inferred_from_payment",
            }
        )


def test_build_rejects_opt_in_false() -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError, match="invoice_whatsapp_opt_in_required"):
        build_invoice_whatsapp_intent_payload(
            intent_id=1,
            invoice_id=2,
            subscription_id=3,
            member_id=4,
            phone_e164="+919876543210",
            idempotency_key="vyon:invoice:2",
            membership_message_class="welcome",
            invoice_whatsapp_opt_in=False,
        )


def test_gms_parity_required_v2_fields_present() -> None:
    """Fields required by GMS record_utility_consent_from_vyon_invoice_opt_in / validate."""
    payload = build_invoice_whatsapp_intent_payload(
        intent_id=3,
        invoice_id=850,
        subscription_id=11,
        member_id=9,
        phone_e164="+918800240055",
        idempotency_key="vyon:invoice:850",
        membership_message_class="renewal",
    )
    for key in (
        "schema_version",
        "intent_id",
        "invoice_id",
        "subscription_id",
        "member_id",
        "phone_e164",
        "invoice_whatsapp_opt_in",
        "utility_consent_idempotency_key",
        "idempotency_key",
        "consent_provenance",
    ):
        assert key in payload
    validated = validate_invoice_whatsapp_intent_payload(payload)
    assert validated["consent_provenance"] == "vyon_payment_capture_checkbox"


def test_phone_normalizer_indian_mobile_valid() -> None:
    assert normalize_phone_e164("9876543210").value == "+919876543210"


def test_phone_normalizer_indian_mobile_invalid_leading_digit() -> None:
    assert not normalize_phone_e164("5123456789").ok


def test_phone_normalizer_explicit_e164() -> None:
    assert normalize_phone_e164("+14155552671").value == "+14155552671"
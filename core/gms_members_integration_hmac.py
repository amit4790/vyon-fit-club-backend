"""HMAC contract for GMS → Vyon read-only member list (server-to-server)."""

from __future__ import annotations

from typing import Final

from core.gms_broadcast_sso_hmac import (
    build_canonical_request,
    current_unix_timestamp,
    generate_request_nonce,
    sign_canonical_request,
    verify_request_signature,
)

GMS_MEMBERS_LIST_PATH: Final = "/api/integrations/gms/members/list"
GMS_MEMBERS_MEMBERSHIP_ELIGIBILITY_PATH: Final = (
    "/api/integrations/gms/members/membership-eligibility"
)
GMS_INVOICE_PDF_PATH: Final = "/api/integrations/gms/invoices/pdf"

__all__ = [
    "GMS_MEMBERS_LIST_PATH",
    "GMS_MEMBERS_MEMBERSHIP_ELIGIBILITY_PATH",
    "GMS_INVOICE_PDF_PATH",
    "build_canonical_request",
    "current_unix_timestamp",
    "generate_request_nonce",
    "sign_canonical_request",
    "verify_request_signature",
]
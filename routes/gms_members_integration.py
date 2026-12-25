"""GMS server-to-server read-only member roster (Broadcast)."""

from __future__ import annotations

import json
from datetime import UTC

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from core.config import settings
from core.gms_broadcast_sso_hmac import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    parse_timestamp_skew,
    verify_request_signature,
)
from core.gms_members_integration_hmac import (
    GMS_INVOICE_PDF_PATH,
    GMS_MEMBERS_LIST_PATH,
    GMS_MEMBERS_MEMBERSHIP_ELIGIBILITY_PATH,
)
from database import get_db
from schemas.gms_members_integration import (
    GmsInvoicePdfRequest,
    GmsMembersListRequest,
    GmsMembersListResponse,
    GmsMembershipEligibilityRequest,
    GmsMembershipEligibilityResponse,
)
from services.gms_invoice_pdf_integration_service import invoice_pdf_for_gms
from services.gms_members_integration_service import (
    GmsMembersIntegrationAuthError,
    GmsMembersIntegrationConfigurationError,
    list_members_for_gms,
    membership_eligibility_for_gms,
    nonce_expires_at,
    register_gms_integration_nonce,
)
from services.invoice_service import InvoiceNotFoundError

router = APIRouter(prefix="/api/integrations/gms", tags=["Integrations"])


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


@router.post(
    "/members/list",
    response_model=GmsMembersListResponse,
    summary="List gym members for GMS Broadcast (server-to-server)",
    include_in_schema=False,
)
async def list_members_for_broadcast(
    request: Request,
    db: Session = Depends(get_db),
) -> GmsMembersListResponse:
    secret = settings.gms_vyon_broadcast_sso_integration_secret.strip()
    expected_slug = settings.gms_members_integration_organization_slug.strip()
    if not secret or not expected_slug:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GMS members integration is not configured",
        )

    raw_body = await request.body()
    timestamp = request.headers.get(HEADER_TIMESTAMP, "")
    nonce = request.headers.get(HEADER_NONCE, "")
    signature = request.headers.get(HEADER_SIGNATURE, "")

    skew = int(settings.gms_vyon_broadcast_sso_request_skew_seconds)
    if not parse_timestamp_skew(timestamp, skew_seconds=skew):
        raise _unauthorized()

    if not verify_request_signature(
        method=request.method,
        path=GMS_MEMBERS_LIST_PATH,
        timestamp=timestamp,
        nonce=nonce,
        raw_body=raw_body,
        provided_signature=signature,
        secret=secret,
    ):
        raise _unauthorized()

    if not register_gms_integration_nonce(
        db,
        nonce=nonce,
        expires_at=nonce_expires_at(skew_seconds=skew),
    ):
        raise _unauthorized()

    try:
        payload = GmsMembersListRequest.model_validate(json.loads(raw_body.decode("utf-8")))
    except (ValueError, json.JSONDecodeError) as exc:
        raise _unauthorized() from exc

    try:
        return list_members_for_gms(
            db,
            payload=payload,
            expected_organization_slug=expected_slug,
        )
    except GmsMembersIntegrationAuthError as exc:
        raise _unauthorized() from exc
    except GmsMembersIntegrationConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GMS members integration is not configured",
        ) from exc


@router.post(
    "/members/membership-eligibility",
    response_model=GmsMembershipEligibilityResponse,
    summary="Batch membership eligibility for GMS Broadcast (server-to-server)",
    include_in_schema=False,
)
async def membership_eligibility_for_broadcast(
    request: Request,
    db: Session = Depends(get_db),
) -> GmsMembershipEligibilityResponse:
    secret = settings.gms_vyon_broadcast_sso_integration_secret.strip()
    expected_slug = settings.gms_members_integration_organization_slug.strip()
    if not secret or not expected_slug:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GMS members integration is not configured",
        )

    raw_body = await request.body()
    timestamp = request.headers.get(HEADER_TIMESTAMP, "")
    nonce = request.headers.get(HEADER_NONCE, "")
    signature = request.headers.get(HEADER_SIGNATURE, "")

    skew = int(settings.gms_vyon_broadcast_sso_request_skew_seconds)
    if not parse_timestamp_skew(timestamp, skew_seconds=skew):
        raise _unauthorized()

    if not verify_request_signature(
        method=request.method,
        path=GMS_MEMBERS_MEMBERSHIP_ELIGIBILITY_PATH,
        timestamp=timestamp,
        nonce=nonce,
        raw_body=raw_body,
        provided_signature=signature,
        secret=secret,
    ):
        raise _unauthorized()

    if not register_gms_integration_nonce(
        db,
        nonce=nonce,
        expires_at=nonce_expires_at(skew_seconds=skew),
    ):
        raise _unauthorized()

    try:
        payload = GmsMembershipEligibilityRequest.model_validate(json.loads(raw_body.decode("utf-8")))
    except (ValueError, json.JSONDecodeError) as exc:
        raise _unauthorized() from exc

    try:
        return membership_eligibility_for_gms(
            db,
            payload=payload,
            expected_organization_slug=expected_slug,
        )
    except GmsMembersIntegrationAuthError as exc:
        raise _unauthorized() from exc
    except GmsMembersIntegrationConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GMS members integration is not configured",
        ) from exc


@router.post(
    "/invoices/pdf",
    summary="Fetch invoice PDF for GMS Broadcast (server-to-server)",
    include_in_schema=False,
)
async def invoice_pdf_for_broadcast(
    request: Request,
    db: Session = Depends(get_db),
):
    secret = settings.gms_vyon_broadcast_sso_integration_secret.strip()
    expected_slug = settings.gms_members_integration_organization_slug.strip()
    if not secret or not expected_slug:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GMS members integration is not configured",
        )

    raw_body = await request.body()
    timestamp = request.headers.get(HEADER_TIMESTAMP, "")
    nonce = request.headers.get(HEADER_NONCE, "")
    signature = request.headers.get(HEADER_SIGNATURE, "")

    skew = int(settings.gms_vyon_broadcast_sso_request_skew_seconds)
    if not parse_timestamp_skew(timestamp, skew_seconds=skew):
        raise _unauthorized()

    if not verify_request_signature(
        method=request.method,
        path=GMS_INVOICE_PDF_PATH,
        timestamp=timestamp,
        nonce=nonce,
        raw_body=raw_body,
        provided_signature=signature,
        secret=secret,
    ):
        raise _unauthorized()

    if not register_gms_integration_nonce(
        db,
        nonce=nonce,
        expires_at=nonce_expires_at(skew_seconds=skew),
    ):
        raise _unauthorized()

    try:
        payload = GmsInvoicePdfRequest.model_validate(json.loads(raw_body.decode("utf-8")))
    except (ValueError, json.JSONDecodeError) as exc:
        raise _unauthorized() from exc

    try:
        content, filename = invoice_pdf_for_gms(
            db,
            payload=payload,
            expected_organization_slug=expected_slug,
        )
    except GmsMembersIntegrationAuthError as exc:
        raise _unauthorized() from exc
    except InvoiceNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found") from None
    except GmsMembersIntegrationConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GMS members integration is not configured",
        ) from exc

    from fastapi.responses import Response

    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(content=content, media_type="application/pdf", headers=headers)
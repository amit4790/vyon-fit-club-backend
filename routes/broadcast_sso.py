"""Admin Broadcast SSO launch (SUPER_ADMIN → GMS handoff)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from dependencies import SessionPayload, require_super_admin
from schemas.broadcast_sso import BroadcastSsoHandoffResponse
from services.gms_vyon_broadcast_sso_client import (
    GmsVyonBroadcastSsoConfigurationError,
    GmsVyonBroadcastSsoUpstreamError,
    request_broadcast_handoff,
)

router = APIRouter(prefix="/api/admin/broadcast", tags=["Broadcast"])


@router.post(
    "/sso",
    response_model=BroadcastSsoHandoffResponse,
    summary="Issue Broadcast SSO handoff via GMS",
    description="Requires SUPER_ADMIN. Returns a one-time code and callback URL for Broadcast.",
    responses={
        200: {"description": "Handoff issued"},
        403: {"description": "Insufficient permissions"},
        502: {"description": "GMS integration unavailable"},
        503: {"description": "Broadcast SSO integration not configured"},
    },
)
def issue_broadcast_sso_handoff(
    session: SessionPayload = Depends(require_super_admin),
) -> BroadcastSsoHandoffResponse:
    vyon_user_id = str(session.user_id).strip()
    if not vyon_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    try:
        return request_broadcast_handoff(vyon_user_id=vyon_user_id)
    except GmsVyonBroadcastSsoConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Broadcast SSO integration is not configured",
        ) from exc
    except GmsVyonBroadcastSsoUpstreamError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not obtain Broadcast sign-in from GMS. Try again later.",
        ) from exc
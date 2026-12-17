"""Trusted GMS member roster reads (Broadcast virtual contacts)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import ceil

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.gms_integration_request_nonce import GmsIntegrationRequestNonce
from schemas.gms_members_integration import (
    GmsIntegrationMemberItem,
    GmsMembersListPagination,
    GmsMembersListRequest,
    GmsMembersListResponse,
)
from services.member_service import MemberService


class GmsMembersIntegrationConfigurationError(Exception):
    pass


class GmsMembersIntegrationAuthError(Exception):
    pass


def _purge_expired_nonces(db: Session, *, before: datetime) -> None:
    db.execute(delete(GmsIntegrationRequestNonce).where(GmsIntegrationRequestNonce.expires_at < before))


def register_gms_integration_nonce(db: Session, *, nonce: str, expires_at: datetime) -> bool:
    cleaned = nonce.strip()
    if not cleaned:
        return False
    now = datetime.now(UTC)
    _purge_expired_nonces(db, before=now)
    row = GmsIntegrationRequestNonce(nonce=cleaned, expires_at=expires_at)
    db.add(row)
    try:
        db.flush()
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def list_members_for_gms(
    db: Session,
    *,
    payload: GmsMembersListRequest,
    expected_organization_slug: str,
) -> GmsMembersListResponse:
    expected = expected_organization_slug.strip().lower()
    provided = payload.gms_organization_slug.strip().lower()
    if not expected or provided != expected:
        raise GmsMembersIntegrationAuthError()

    service = MemberService(db)
    try:
        members, total, summaries = service.list_members(
            page=payload.page,
            page_size=payload.page_size,
            search=payload.search,
            membership_status=payload.membership_status,
        )
    except ValueError as exc:
        raise GmsMembersIntegrationAuthError() from exc

    items: list[GmsIntegrationMemberItem] = []
    for member in members:
        summary = summaries.get(member.id)
        membership_status = summary.status_key if summary else None
        items.append(
            GmsIntegrationMemberItem(
                member_id=member.id,
                full_name=member.full_name,
                mobile_number=member.mobile_number,
                email=member.email,
                member_status=member.status if member.status in ("active", "inactive") else "inactive",
                membership_status=membership_status,
                membership_plan=summary.plan_label if summary else None,
                membership_start_date=summary.start_date if summary else None,
                membership_expiry_date=summary.end_date if summary else None,
            )
        )

    total_pages = max(1, ceil(total / payload.page_size)) if total else 1
    return GmsMembersListResponse(
        data=items,
        pagination=GmsMembersListPagination(
            page=payload.page,
            page_size=payload.page_size,
            total_items=total,
            total_pages=total_pages,
        ),
    )


def nonce_expires_at(*, skew_seconds: int) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=max(skew_seconds * 2, 60))
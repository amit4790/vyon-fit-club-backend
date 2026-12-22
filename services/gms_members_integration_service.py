"""Trusted GMS member roster reads (Broadcast virtual contacts)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import ceil

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.gms_integration_request_nonce import GmsIntegrationRequestNonce
from collections import defaultdict
from datetime import date
from typing import Literal

from core.membership_lifecycle import STATUS_SCHEDULED, is_effective_active
from models.member import Member
from repositories.member_repository import MemberRepository
from repositories.subscription_repository import SubscriptionRepository
from schemas.gms_members_integration import (
    GmsIntegrationMemberItem,
    GmsIntegrationPaymentStatus,
    GmsMembershipEligibilityCurrentMembership,
    GmsMembershipEligibilityMember,
    GmsMembershipEligibilityRequest,
    GmsMembershipEligibilityResponse,
    GmsMembershipEligibilityScheduledSuccessor,
    GmsMembersListPagination,
    GmsMembersListRequest,
    GmsMembersListResponse,
)
from services.member_service import MemberService

_PAYMENT_STATUSES: frozenset[str] = frozenset({"pending", "partial", "paid"})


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


def _validate_organization_slug(*, provided: str, expected_organization_slug: str) -> None:
    expected = expected_organization_slug.strip().lower()
    slug = provided.strip().lower()
    if not expected or slug != expected:
        raise GmsMembersIntegrationAuthError()


def _integration_member_status(member: Member) -> Literal["active", "inactive"]:
    if member.status == "active":
        return "active"
    return "inactive"


def _normalize_payment_status(raw: str | None) -> GmsIntegrationPaymentStatus:
    normalized = (raw or "").strip().lower()
    if normalized in _PAYMENT_STATUSES:
        return normalized  # type: ignore[return-value]
    return "unknown"


def _effective_active_subscription(
    subscriptions: list,
    *,
    today: date,
):
    effective = [
        row
        for row in subscriptions
        if is_effective_active(
            status=row.status,
            start_date=row.start_date,
            end_date=row.end_date,
            today=today,
        )
    ]
    if not effective:
        return None
    return min(effective, key=lambda row: (row.end_date, row.id))


def _current_membership_snapshot(subscription) -> GmsMembershipEligibilityCurrentMembership:
    return GmsMembershipEligibilityCurrentMembership(
        subscription_id=int(subscription.id),
        status=str(subscription.status),
        start_date=subscription.start_date,
        end_date=subscription.end_date,
        payment_status=_normalize_payment_status(subscription.payment_status),
    )


def _scheduled_successor_snapshot(subscription) -> GmsMembershipEligibilityScheduledSuccessor:
    predecessor_id = subscription.resume_after_subscription_id
    if predecessor_id is None:
        raise ValueError("scheduled successor missing resume_after_subscription_id")
    return GmsMembershipEligibilityScheduledSuccessor(
        subscription_id=int(subscription.id),
        status=str(subscription.status),
        start_date=subscription.start_date,
        end_date=subscription.end_date,
        payment_status=_normalize_payment_status(subscription.payment_status),
        resume_after_subscription_id=int(predecessor_id),
    )


def membership_eligibility_for_gms(
    db: Session,
    *,
    payload: GmsMembershipEligibilityRequest,
    expected_organization_slug: str,
) -> GmsMembershipEligibilityResponse:
    _validate_organization_slug(
        provided=payload.gms_organization_slug,
        expected_organization_slug=expected_organization_slug,
    )

    requested_ids = list(payload.member_ids)
    member_repo = MemberRepository(db)
    subscription_repo = SubscriptionRepository(db)

    members = member_repo.list_members_by_ids(requested_ids)
    found_ids = {member.id for member in members}
    not_found_member_ids = [member_id for member_id in requested_ids if member_id not in found_ids]

    if not members:
        return GmsMembershipEligibilityResponse(members=[], not_found_member_ids=not_found_member_ids)

    member_ids_found = [member.id for member in members]
    all_subscriptions = subscription_repo.list_subscriptions_for_member_ids(member_ids_found)
    subscriptions_by_member: dict[int, list] = defaultdict(list)
    for row in all_subscriptions:
        subscriptions_by_member[int(row.member_id)].append(row)

    today = date.today()
    effective_by_member: dict[int, object | None] = {
        member_id: _effective_active_subscription(subscriptions_by_member.get(member_id, []), today=today)
        for member_id in member_ids_found
    }

    predecessor_ids = [
        int(row.id) for row in effective_by_member.values() if row is not None
    ]
    scheduled_rows = subscription_repo.list_scheduled_successors_for_predecessor_ids(predecessor_ids)
    scheduled_by_predecessor: dict[int, list] = defaultdict(list)
    for row in scheduled_rows:
        if row.resume_after_subscription_id is None:
            continue
        if row.status != STATUS_SCHEDULED:
            continue
        scheduled_by_predecessor[int(row.resume_after_subscription_id)].append(row)

    members_out: list[GmsMembershipEligibilityMember] = []
    for member in members:
        current_row = effective_by_member.get(member.id)
        current_membership = (
            _current_membership_snapshot(current_row) if current_row is not None else None
        )
        successors: list[GmsMembershipEligibilityScheduledSuccessor] = []
        if current_row is not None:
            for sched in scheduled_by_predecessor.get(int(current_row.id), []):
                if int(sched.member_id) != int(member.id):
                    continue
                successors.append(_scheduled_successor_snapshot(sched))

        members_out.append(
            GmsMembershipEligibilityMember(
                member_id=member.id,
                member_status=_integration_member_status(member),
                current_membership=current_membership,
                scheduled_successors=successors,
            )
        )

    return GmsMembershipEligibilityResponse(
        members=members_out,
        not_found_member_ids=not_found_member_ids,
    )
"""GMS integration — read-only member roster for Broadcast."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, StrictInt, field_validator


class GmsMembersListRequest(BaseModel):
    """Caller identity is validated against configured GMS organisation slug."""

    gms_organization_slug: str = Field(..., min_length=1, max_length=64)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=200)
    search: str | None = Field(default=None, max_length=200)
    membership_status: str | None = Field(default=None, max_length=64)


class GmsIntegrationMemberItem(BaseModel):
    member_id: int
    full_name: str
    mobile_number: str
    email: str | None = None
    member_status: Literal["active", "inactive"]
    membership_status: (
        Literal["active", "active_pending_payment", "inactive_unpaid", "expired", "none"] | None
    ) = None
    membership_plan: str | None = None
    membership_start_date: date | None = None
    membership_expiry_date: date | None = None


class GmsMembersListPagination(BaseModel):
    page: int
    page_size: int
    total_items: int
    total_pages: int


class GmsMembersListResponse(BaseModel):
    data: list[GmsIntegrationMemberItem]
    pagination: GmsMembersListPagination


GmsIntegrationPaymentStatus = Literal["pending", "partial", "paid", "unknown"]


class GmsMembershipEligibilityRequest(BaseModel):
    """Batch membership eligibility lookup for Broadcast automation."""

    gms_organization_slug: str = Field(..., min_length=1, max_length=64)
    member_ids: list[StrictInt] = Field(...)

    @field_validator("member_ids", mode="before")
    @classmethod
    def validate_member_ids_before_coercion(cls, value: object) -> list[int]:
        """
        Validate raw JSON list elements before Pydantic integer coercion.

        ``list[StrictInt]`` alone still follows parsing order; this hook inspects
        the original types (reject bool/float/str) then dedupes.
        """
        if not isinstance(value, list):
            raise ValueError("member_ids must be a list")
        seen: set[int] = set()
        ordered: list[int] = []
        for raw in value:
            if type(raw) is bool:
                raise ValueError("member_ids must be positive integers")
            if type(raw) is not int:
                raise ValueError("member_ids must be positive integers")
            if raw <= 0:
                raise ValueError("member_ids must be positive integers")
            if raw in seen:
                continue
            seen.add(raw)
            ordered.append(raw)
        if not ordered:
            raise ValueError("member_ids must not be empty")
        if len(ordered) > 200:
            raise ValueError("member_ids must not exceed 200 unique IDs")
        return ordered


class GmsMembershipEligibilityCurrentMembership(BaseModel):
    subscription_id: int
    status: str
    start_date: date
    end_date: date
    payment_status: GmsIntegrationPaymentStatus


class GmsMembershipEligibilityScheduledSuccessor(BaseModel):
    subscription_id: int
    status: str
    start_date: date
    end_date: date
    payment_status: GmsIntegrationPaymentStatus
    resume_after_subscription_id: int


class GmsMembershipEligibilityMember(BaseModel):
    member_id: int
    member_status: Literal["active", "inactive"]
    current_membership: GmsMembershipEligibilityCurrentMembership | None = None
    scheduled_successors: list[GmsMembershipEligibilityScheduledSuccessor] = Field(default_factory=list)


class GmsMembershipEligibilityResponse(BaseModel):
    members: list[GmsMembershipEligibilityMember]
    not_found_member_ids: list[int]


class GmsInvoicePdfRequest(BaseModel):
    """
    Trusted invoice PDF fetch for GMS Broadcast invoice WhatsApp (W6).

    Vyon deployment is single-organisation: trust boundary is the configured
    ``gms_organization_slug`` plus HMAC (not a per-request GMS organisation UUID).
    """

    gms_organization_slug: str = Field(..., min_length=1, max_length=64)
    invoice_id: StrictInt = Field(..., gt=0)
    member_id: StrictInt = Field(..., gt=0)
    subscription_id: StrictInt = Field(..., gt=0)
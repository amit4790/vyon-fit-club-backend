"""GMS integration — read-only member roster for Broadcast."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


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
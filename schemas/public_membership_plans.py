"""Public marketing schemas for membership plan pricing (no admin identifiers)."""

from pydantic import BaseModel, Field


class PublicMembershipPlanOption(BaseModel):
    variant: str | None
    duration_months: int
    duration_label: str
    base_price: float = Field(..., ge=0)
    tax_percent: float = Field(..., ge=0)
    tax_amount: float = Field(..., ge=0)
    total_price: float = Field(..., ge=0)


class PublicMembershipPlanFamily(BaseModel):
    family: str
    description: str
    includes: list[str]
    options: list[PublicMembershipPlanOption]


class PublicMembershipPlansResponse(BaseModel):
    message: str
    data: list[PublicMembershipPlanFamily]
"""
Subscription and Membership Plan Schemas
"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class PlanOptionResponse(BaseModel):
    id: int
    sku: str
    label: str
    variant: str | None
    duration_months: int
    duration_label: str
    base_price: float
    tax_percent: float
    tax_amount: float
    total_price: float


class PlanFamilyResponse(BaseModel):
    family: str
    description: str
    includes: list[str]
    options: list[PlanOptionResponse]


class PlanCatalogResponse(BaseModel):
    message: str
    data: list[PlanFamilyResponse]


class PlanPriceUpdateRequest(BaseModel):
    base_price: float = Field(..., gt=0)
    tax_percent: float | None = Field(default=None, ge=0, le=100)


class PlanOptionOperationResponse(BaseModel):
    message: str
    data: PlanOptionResponse


class AssignSubscriptionRequest(BaseModel):
    plan_id: int = Field(..., ge=1)
    start_date: date = Field(default_factory=date.today)
    duration_value: int | None = Field(default=None, gt=0)
    duration_unit: Literal["months", "days"] | None = None
    bonus_duration_value: int | None = Field(default=None, ge=0)
    bonus_duration_unit: Literal["months", "days"] | None = None
    assignment_intent: Literal["new", "renew", "conversion"] = Field(
        default="new",
        description=(
            "renew=stack after current end (no pause); "
            "new or conversion=start immediately and auto-pause any effective active membership"
        ),
    )

    @model_validator(mode="after")
    def validate_duration_fields(self) -> "AssignSubscriptionRequest":
        if (self.duration_value is None) != (self.duration_unit is None):
            raise ValueError("Duration value and unit must be provided together")
        if self.bonus_duration_value is None and self.bonus_duration_unit is None:
            return self
        if self.bonus_duration_value is None or self.bonus_duration_unit is None:
            raise ValueError("Bonus duration value and unit must be provided together")
        return self


class ConvertMembershipRequest(BaseModel):
    """Start a new plan immediately and pause the current effective membership."""

    plan_id: int = Field(..., ge=1)
    start_date: date | None = None
    duration_value: int | None = Field(default=None, gt=0)
    duration_unit: Literal["months", "days"] | None = None
    bonus_duration_value: int | None = Field(default=None, ge=0)
    bonus_duration_unit: Literal["months", "days"] | None = None

    @model_validator(mode="after")
    def validate_duration_fields(self) -> "ConvertMembershipRequest":
        if (self.duration_value is None) != (self.duration_unit is None):
            raise ValueError("Duration value and unit must be provided together")
        if self.bonus_duration_value is None and self.bonus_duration_unit is None:
            return self
        if self.bonus_duration_value is None or self.bonus_duration_unit is None:
            raise ValueError("Bonus duration value and unit must be provided together")
        return self


class ChangeSubscriptionPlanRequest(BaseModel):
    plan_id: int = Field(..., ge=1)
    start_date: date | None = None
    duration_value: int | None = Field(default=None, gt=0)
    duration_unit: Literal["months", "days"] | None = None
    bonus_duration_value: int | None = Field(default=None, ge=0)
    bonus_duration_unit: Literal["months", "days"] | None = None

    @model_validator(mode="after")
    def validate_duration_fields(self) -> "ChangeSubscriptionPlanRequest":
        if (self.duration_value is None) != (self.duration_unit is None):
            raise ValueError("Duration value and unit must be provided together")
        if self.bonus_duration_value is None and self.bonus_duration_unit is None:
            return self
        if self.bonus_duration_value is None or self.bonus_duration_unit is None:
            raise ValueError("Bonus duration value and unit must be provided together")
        return self


class SubscriptionResponse(BaseModel):
    id: int
    member_id: int
    member_name: str | None = None
    plan_id: int
    plan_family: str
    plan_variant: str | None
    plan_label: str
    duration_label: str
    duration_value: int | None = None
    duration_unit: str | None = None
    bonus_duration_value: int | None = None
    bonus_duration_unit: str | None = None
    start_date: date
    end_date: date
    status: str
    base_price: float
    tax_percent: float
    tax_amount: float
    total_amount: float
    payment_status: str
    paused_at: str | None = None
    resumed_at: str | None = None
    remaining_days: int | None = None
    resume_after_subscription_id: int | None = None
    assignment_intent: str | None = None


class SubscriptionNotificationResponse(BaseModel):
    channel: str
    target: str | None
    status: str
    message: str
    mock_message_id: str | None


class SubscriptionOperationResponse(BaseModel):
    message: str
    data: SubscriptionResponse
    notifications: list[SubscriptionNotificationResponse] = Field(default_factory=list)


class MemberSubscriptionsResponse(BaseModel):
    message: str
    data: list[SubscriptionResponse]


class ExpiringSubscriptionsResponse(BaseModel):
    message: str
    data: list[SubscriptionResponse]
    pagination: dict


class CancelSubscriptionResponse(BaseModel):
    message: str
    data: SubscriptionResponse


class ExpiredMembershipCronResponse(BaseModel):
    message: str
    run_date: str
    subscriptions_marked_expired: int
    members_device_synced: int
    members_disabled_on_device: int
    members_still_enabled_on_device: int


class MorningDeviceAccessCronResponse(BaseModel):
    message: str
    run_date: str
    members_candidates: int
    members_device_synced: int
    members_disabled_on_device: int
    members_still_enabled_on_device: int

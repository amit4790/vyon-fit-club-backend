"""
Subscription business logic and pricing calculations.
"""

from __future__ import annotations

import io
import json
import logging
from calendar import monthrange
from dataclasses import asdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

from core.config import settings
from core.membership_business_date import membership_business_today
from core.membership_lifecycle import (
    ASSIGNMENT_INTENT_CONVERSION,
    ASSIGNMENT_INTENT_NEW,
    ASSIGNMENT_INTENT_RENEW,
    STATUS_CANCELLED,
    STATUS_SCHEDULED,
    is_effective_active,
)
from models import Invoice, Member, MembershipPlan, MembershipSubscription
from services.membership_lifecycle_service import (
    EffectiveMembershipConflictError,
    InvalidLifecycleTransitionError,
    MembershipLifecycleService,
)
from repositories.invoice_repository import InvoiceRepository
from core.member_visibility import is_unrestricted_viewer_role
from repositories.subscription_repository import SubscriptionRepository
from schemas.subscription import (
    PlanFamilyResponse,
    PlanOptionResponse,
    SubscriptionResponse,
)
from services.notification_service import NotificationService

logger = logging.getLogger(__name__)


class MemberNotFoundError(Exception):
    """Raised when a member does not exist."""


class PlanNotFoundError(Exception):
    """Raised when a membership plan does not exist."""


class SubscriptionConflictError(Exception):
    """Raised when assigning a subscription overlaps with active dates."""


class SubscriptionNotFoundError(Exception):
    """Raised when a subscription does not exist."""


@dataclass
class ExpiringResult:
    items: list[SubscriptionResponse]
    total_items: int


class SubscriptionService:
    """Business logic for membership plans and subscriptions."""

    def __init__(self, db: Session, *, viewer_role: str | None = None):
        self.db = db
        self.viewer_role = viewer_role
        self.repo = SubscriptionRepository(db, viewer_role=viewer_role)
        self.invoice_repo = InvoiceRepository(db)
        self.notifier = NotificationService()

    def _subscription_visible_or_raise(self, subscription_id: int) -> MembershipSubscription:
        row = self.repo.get_subscription_by_id(subscription_id)
        if not row:
            raise SubscriptionNotFoundError("Subscription not found")
        if self.viewer_role is not None and not is_unrestricted_viewer_role(self.viewer_role):
            if not self.repo.get_member_by_id(row.member_id):
                raise SubscriptionNotFoundError("Subscription not found")
        return row

    @staticmethod
    def _to_money(value: Decimal | float | int) -> Decimal:
        return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @staticmethod
    def _add_months(start_date: date, months: int) -> date:
        month = start_date.month - 1 + months
        year = start_date.year + month // 12
        month = month % 12 + 1
        day = min(start_date.day, monthrange(year, month)[1])
        return date(year, month, day)

    @staticmethod
    def _format_duration_label(duration_value: int, duration_unit: str) -> str:
        unit_label = "Month" if duration_unit == "months" and duration_value == 1 else (
            "Months" if duration_unit == "months" else ("Day" if duration_value == 1 else "Days")
        )
        return f"{duration_value} {unit_label}"

    def _sync_pending_invoice_catalogue_placeholders(
        self,
        invoice: Invoice,
        *,
        catalogue_total: Decimal,
        row: MembershipSubscription,
    ) -> None:
        """
        Refresh list-price placeholders on an unpaid, unnegotiated invoice when catalogue pricing changes.

        Leaves paid/partial invoices, prior collections, and pre-agreed financial snapshots untouched.
        """
        if invoice.status in {"paid", "partial"}:
            return

        total_paid = self._to_money(invoice.total_paid if invoice.total_paid is not None else 0)
        if total_paid > Decimal("0.00"):
            return

        amount_paid_today = self._to_money(
            invoice.amount_paid_today if invoice.amount_paid_today is not None else 0
        )
        if amount_paid_today > Decimal("0.00"):
            return

        if invoice.final_amount_received is not None:
            agreed_final = self._to_money(invoice.final_amount_received)
            if agreed_final > Decimal("0.00"):
                return

        invoice.original_price = float(catalogue_total)
        invoice.amount = float(catalogue_total)
        invoice.final_amount_received = None
        invoice.discount_amount = None
        invoice.discount_percentage = None
        invoice.gst_amount = None
        invoice.outstanding_balance = float(catalogue_total)
        invoice.status = "pending"
        row.payment_status = "pending"
        invoice.paid_at = None

    @classmethod
    def _format_combined_duration_label(
        cls,
        duration_value: int,
        duration_unit: str,
        bonus_duration_value: int | None = None,
        bonus_duration_unit: str | None = None,
    ) -> str:
        paid_label = cls._format_duration_label(duration_value, duration_unit)
        if not bonus_duration_value or bonus_duration_value <= 0 or not bonus_duration_unit:
            return paid_label
        if duration_unit == bonus_duration_unit:
            if duration_unit == "months":
                unit_label = "Month" if duration_value == 1 and bonus_duration_value == 1 else "Months"
            else:
                unit_label = "Day" if duration_value == 1 and bonus_duration_value == 1 else "Days"
            return f"{duration_value} + {bonus_duration_value} {unit_label}"
        bonus_label = cls._format_duration_label(bonus_duration_value, bonus_duration_unit)
        return f"{paid_label} + {bonus_label}"

    def _calculate_end_date(self, *, start_date: date, duration_value: int, duration_unit: str) -> date:
        if duration_unit == "months":
            return self._add_months(start_date, duration_value) - timedelta(days=1)
        return start_date + timedelta(days=duration_value - 1)

    def _calculate_end_date_with_bonus(
        self,
        *,
        start_date: date,
        duration_value: int,
        duration_unit: str,
        bonus_duration_value: int | None = None,
        bonus_duration_unit: str | None = None,
    ) -> date:
        paid_end = self._calculate_end_date(
            start_date=start_date,
            duration_value=duration_value,
            duration_unit=duration_unit,
        )
        if not bonus_duration_value or bonus_duration_value <= 0 or not bonus_duration_unit:
            return paid_end
        bonus_start = paid_end + timedelta(days=1)
        return self._calculate_end_date(
            start_date=bonus_start,
            duration_value=bonus_duration_value,
            duration_unit=bonus_duration_unit,
        )

    @staticmethod
    def _normalize_bonus(
        bonus_duration_value: int | None,
        bonus_duration_unit: str | None,
    ) -> tuple[int | None, str | None]:
        if bonus_duration_value is None or bonus_duration_value <= 0 or not bonus_duration_unit:
            return None, None
        return bonus_duration_value, bonus_duration_unit

    def _resolve_duration_label(self, row: MembershipSubscription) -> str:
        if row.duration_label:
            return row.duration_label

        if row.duration_value and row.duration_unit:
            return self._format_combined_duration_label(
                row.duration_value,
                row.duration_unit,
                row.bonus_duration_value,
                row.bonus_duration_unit,
            )

        if row.plan is None:
            total_days = (row.end_date - row.start_date).days + 1
            return self._format_duration_label(max(total_days, 1), "days")

        default_end_date = self._add_months(row.start_date, row.plan.duration_months) - timedelta(days=1)
        if row.end_date == default_end_date:
            return row.plan.duration_label

        total_days = (row.end_date - row.start_date).days + 1
        return self._format_duration_label(max(total_days, 1), "days")

    def _sync_expired_subscriptions_for_member(
        self,
        member_id: int,
        today: date,
        *,
        lifecycle: MembershipLifecycleService | None = None,
    ) -> set[int]:
        """
        Expire overdue active rows for one member without committing.

        Caller must hold ``lock_member_for_lifecycle`` for ``member_id``.
        """
        lifecycle = lifecycle or MembershipLifecycleService(self.db)
        affected: set[int] = set()
        expired = self.repo.list_expired_subscriptions_for_member(member_id, today)
        for row in expired:
            affected.update(
                lifecycle.complete_subscription_and_continue(
                    row,
                    today=today,
                    assume_lock_held=True,
                )
            )
        return affected

    def sync_expired_subscriptions(self) -> None:
        """Mark overdue active subscriptions expired, resume stack, sync device."""
        today = membership_business_today()
        expired = self.repo.list_expired_subscriptions(today=today)
        if not expired:
            return

        lifecycle = MembershipLifecycleService(self.db)
        affected_member_ids: set[int] = set()
        member_ids = sorted({row.member_id for row in expired})
        for member_id in member_ids:
            try:
                lifecycle.lock_member_for_lifecycle(member_id)
                affected_member_ids |= self._sync_expired_subscriptions_for_member(
                    member_id,
                    today,
                    lifecycle=lifecycle,
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

        self.run_nightly_device_deactivation(today=today, extra_member_ids=affected_member_ids)

    def run_nightly_device_deactivation(
        self,
        *,
        today: date | None = None,
        extra_member_ids: set[int] | None = None,
    ) -> dict[str, int]:
        """
        Queue Group 2 for members without effective membership (nightly deactivation only).
        """
        business_today = today or membership_business_today()
        member_ids = self.repo.list_member_ids_needing_device_disable(business_today)
        if extra_member_ids:
            for member_id in extra_member_ids:
                if not self.repo.member_has_active_membership(member_id, business_today):
                    member_ids.add(member_id)
        disabled, still_enabled = self._sync_device_access_for_members(
            member_ids,
            direction="deactivate_only",
            today=business_today,
        )
        return {
            "members_device_synced": len(member_ids),
            "members_disabled_on_device": disabled,
            "members_still_enabled_on_device": still_enabled,
        }

    def run_morning_device_access_reactivation(self) -> dict[str, int | str]:
        """
        Morning recovery (7:00 Asia/Kolkata): reactivate Group 1 for entitled members
        currently marked deactivated on device.
        """
        today = membership_business_today()
        member_ids = self.repo.list_member_ids_deactivated_with_effective_membership(today)
        member_id_set = set(member_ids)
        disabled, still_enabled = self._sync_device_access_for_members(
            member_id_set,
            direction="reactivate_only",
            today=today,
        )
        return {
            "run_date": today.isoformat(),
            "members_candidates": len(member_ids),
            "members_device_synced": len(member_id_set),
            "members_disabled_on_device": disabled,
            "members_still_enabled_on_device": still_enabled,
        }

    def run_nightly_expired_membership_sync(self) -> dict[str, int | str]:
        """
        Nightly cron: expire overdue subscriptions, activate scheduled successors,
        then deactivate device access (Group 2 only).
        """
        today = membership_business_today()
        expired = self.repo.list_expired_subscriptions(today=today)
        subscriptions_marked_expired = len(expired)
        lifecycle = MembershipLifecycleService(self.db)
        lifecycle_affected: set[int] = set()
        for member_id in sorted({row.member_id for row in expired}):
            try:
                lifecycle.lock_member_for_lifecycle(member_id)
                lifecycle_affected.update(
                    self._sync_expired_subscriptions_for_member(
                        member_id,
                        today,
                        lifecycle=lifecycle,
                    )
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

        device_stats = self.run_nightly_device_deactivation(
            today=today,
            extra_member_ids=lifecycle_affected,
        )

        return {
            "run_date": today.isoformat(),
            "subscriptions_marked_expired": subscriptions_marked_expired,
            **device_stats,
        }

    @staticmethod
    def _member_device_access_matches_entitlement(member: Member, *, enabled: bool) -> bool:
        """True when persisted device-access fields already match membership entitlement."""
        expected_grp = (
            settings.device_access_group_active
            if enabled
            else settings.device_access_group_denied
        )
        if member.device_access_enabled is None or member.device_access_grp is None:
            return False
        return member.device_access_enabled == enabled and member.device_access_grp == expected_grp

    def _sync_device_access_for_members(
        self,
        member_ids: set[int],
        *,
        direction: Literal["deactivate_only", "reactivate_only", "match_entitlement"] = "match_entitlement",
        today: date | None = None,
    ) -> tuple[int, int]:
        """Queue Grp USERINFO updates subject to ``direction`` and PUSH registration guards."""
        disabled = 0
        still_enabled = 0
        if not member_ids or not settings.device_push_enabled:
            return disabled, still_enabled

        from services.push_device_service import PushDeviceService

        business_today = today or membership_business_today()
        push = PushDeviceService(self.db)
        for member_id in member_ids:
            member = self.repo.get_member_by_id(member_id)
            if not member:
                continue
            entitled = self.repo.member_has_active_membership(member_id, business_today)
            if direction == "deactivate_only":
                if entitled:
                    still_enabled += 1
                    continue
                enabled = False
            elif direction == "reactivate_only":
                if not entitled:
                    disabled += 1
                    continue
                enabled = True
            else:
                enabled = entitled

            if self._member_device_access_matches_entitlement(member, enabled=enabled):
                if enabled:
                    still_enabled += 1
                else:
                    disabled += 1
                continue
            try:
                push.set_member_access_on_devices(
                    member_id,
                    member.full_name,
                    enabled=enabled,
                )
                if enabled:
                    still_enabled += 1
                else:
                    disabled += 1
            except Exception:
                logger.exception(
                    "Failed to sync device access after membership change",
                    extra={"member_id": member_id, "enabled": enabled},
                )
        return disabled, still_enabled

    def get_plan_catalog(self) -> list[PlanFamilyResponse]:
        plans = self.repo.list_active_plans()

        grouped: dict[str, PlanFamilyResponse] = {}
        for plan in plans:
            family_key = plan.family_name.upper()
            if family_key not in grouped:
                includes = []
                if plan.includes_json:
                    try:
                        includes = [str(item) for item in json.loads(plan.includes_json)]
                    except json.JSONDecodeError:
                        includes = []

                grouped[family_key] = PlanFamilyResponse(
                    family=family_key,
                    description=plan.description or "",
                    includes=includes,
                    options=[],
                )

            base_price = self._to_money(plan.base_price)
            tax_percent = self._to_money(plan.tax_percent)
            tax_amount = self._to_money(base_price * tax_percent / Decimal("100"))
            total_price = self._to_money(base_price + tax_amount)

            grouped[family_key].options.append(
                PlanOptionResponse(
                    id=plan.id,
                    sku=plan.name,
                    label=plan.name,
                    variant=plan.variant_name,
                    duration_months=plan.duration_months,
                    duration_label=plan.duration_label,
                    base_price=float(base_price),
                    tax_percent=float(tax_percent),
                    tax_amount=float(tax_amount),
                    total_price=float(total_price),
                )
            )

        return list(grouped.values())

    def _plan_to_option(self, plan: MembershipPlan) -> PlanOptionResponse:
        base_price = self._to_money(plan.base_price)
        tax_percent = self._to_money(plan.tax_percent)
        tax_amount = self._to_money(base_price * tax_percent / Decimal("100"))
        total_price = self._to_money(base_price + tax_amount)

        return PlanOptionResponse(
            id=plan.id,
            sku=plan.name,
            label=plan.name,
            variant=plan.variant_name,
            duration_months=plan.duration_months,
            duration_label=plan.duration_label,
            base_price=float(base_price),
            tax_percent=float(tax_percent),
            tax_amount=float(tax_amount),
            total_price=float(total_price),
        )

    def update_plan_pricing(
        self,
        *,
        plan_id: int,
        base_price: Decimal | float,
        tax_percent: Decimal | float | None,
    ) -> PlanOptionResponse:
        plan = self.repo.get_plan_by_id(plan_id)
        if not plan:
            raise PlanNotFoundError("Membership plan not found")

        normalized_base = self._to_money(base_price)
        normalized_tax = self._to_money(tax_percent if tax_percent is not None else plan.tax_percent)
        normalized_total = self._to_money(normalized_base + (normalized_base * normalized_tax / Decimal("100")))

        plan.base_price = float(normalized_base)
        plan.tax_percent = float(normalized_tax)
        plan.total_price = float(normalized_total)
        plan.price = float(normalized_total)

        try:
            self.db.commit()
            self.db.refresh(plan)
        except Exception:
            self.db.rollback()
            raise

        return self._plan_to_option(plan)

    def assign_subscription(
        self,
        member_id: int,
        plan_id: int,
        start_date: date,
        duration_value: int | None = None,
        duration_unit: str | None = None,
        bonus_duration_value: int | None = None,
        bonus_duration_unit: str | None = None,
        *,
        assignment_intent: str = ASSIGNMENT_INTENT_NEW,
    ) -> tuple[SubscriptionResponse, list[dict]]:
        member = self.repo.get_member_by_id(member_id)
        if not member:
            raise MemberNotFoundError("Member not found")

        plan = self.repo.get_active_plan_by_id(plan_id)
        if not plan:
            raise PlanNotFoundError("Membership plan not found")

        today = membership_business_today()
        lifecycle = MembershipLifecycleService(self.db)

        try:
            lifecycle.lock_member_for_lifecycle(member_id)
            self._sync_expired_subscriptions_for_member(member_id, today, lifecycle=lifecycle)
            effective_start, renew_anchor = lifecycle.validate_new_assignment(
                member_id,
                intent=assignment_intent,
                start_date=start_date,
                today=today,
                assume_lock_held=True,
            )
        except InvalidLifecycleTransitionError as exc:
            if "Member not found" in str(exc):
                raise MemberNotFoundError("Member not found") from exc
            raise

        initial_status = lifecycle.resolve_initial_status(
            intent=assignment_intent,
            start_date=effective_start,
            today=today,
        )

        base_price = self._to_money(plan.base_price)
        tax_percent = self._to_money(plan.tax_percent)
        tax_amount = self._to_money(base_price * tax_percent / Decimal("100"))
        total_amount = self._to_money(base_price + tax_amount)

        effective_duration_value = duration_value if duration_value is not None else plan.duration_months
        effective_duration_unit = duration_unit if duration_unit is not None else "months"
        effective_bonus_value, effective_bonus_unit = self._normalize_bonus(
            bonus_duration_value,
            bonus_duration_unit,
        )
        duration_label = self._format_combined_duration_label(
            effective_duration_value,
            effective_duration_unit,
            effective_bonus_value,
            effective_bonus_unit,
        )
        end_date = self._calculate_end_date_with_bonus(
            start_date=effective_start,
            duration_value=effective_duration_value,
            duration_unit=effective_duration_unit,
            bonus_duration_value=effective_bonus_value,
            bonus_duration_unit=effective_bonus_unit,
        )

        row = MembershipSubscription(
            member_id=member_id,
            plan_id=plan.id,
            start_date=effective_start,
            end_date=end_date,
            duration_value=effective_duration_value,
            duration_unit=effective_duration_unit,
            bonus_duration_value=effective_bonus_value,
            bonus_duration_unit=effective_bonus_unit,
            duration_label=duration_label,
            status=initial_status,
            payment_status="pending",
            base_price=float(base_price),
            tax_percent=float(tax_percent),
            tax_amount=float(tax_amount),
            total_amount=float(total_amount),
            assignment_intent=assignment_intent,
        )

        invoice = Invoice(
            member_id=member_id,
            subscription_id=0,
            amount=float(total_amount),
            original_price=float(total_amount),
            status="pending",
        )

        try:
            paused_superseded = lifecycle.supersede_effective_active_if_required(
                member_id,
                intent=assignment_intent,
                today=today,
                new_start_date=effective_start,
            )
            row = self.repo.create_subscription(row)
            if paused_superseded is not None:
                lifecycle.link_paused_subscriptions_to_new_active(
                    member_id,
                    new_active_id=row.id,
                    pause_effective_id=paused_superseded.id,
                    today=today,
                )
            if row.status == STATUS_SCHEDULED:
                anchor = renew_anchor
                if anchor is None and assignment_intent in (
                    ASSIGNMENT_INTENT_NEW,
                    ASSIGNMENT_INTENT_CONVERSION,
                ):
                    anchor = lifecycle.get_effective_active(member_id, today)
                if anchor is not None and anchor.id != row.id:
                    lifecycle.link_scheduled_renewal_to_anchor(row, anchor=anchor)
            invoice.subscription_id = row.id
            self.invoice_repo.create_invoice(invoice)
            from services.membership_welcome_staging_service import (
                stage_membership_welcome_on_assignment_if_first_ever,
            )

            stage_membership_welcome_on_assignment_if_first_ever(
                self.db,
                member_id=member_id,
                subscription_id=row.id,
            )
            self.db.commit()
            self.db.refresh(row)
            self.db.refresh(invoice)
        except Exception:
            self.db.rollback()
            raise

        # Welcome WhatsApp is staged in the assignment transaction (W7 outbox); no Vyon Meta send.
        invoice_results = self.notifier.send_invoice_issued(
            member_name=member.full_name,
            email=member.email,
            phone=member.phone,
            invoice_id=invoice.id,
            amount=float(invoice.amount),
        )

        notifications = [asdict(item) for item in invoice_results]
        # New active plan → re-enable face/access on biometric devices.
        self._sync_device_access_for_members({member_id})
        return self._to_subscription_response(row, duration_label_override=duration_label), notifications

    def convert_membership(
        self,
        member_id: int,
        plan_id: int,
        start_date: date | None = None,
        duration_value: int | None = None,
        duration_unit: str | None = None,
        bonus_duration_value: int | None = None,
        bonus_duration_unit: str | None = None,
    ) -> tuple[SubscriptionResponse, list[dict]]:
        effective_start = start_date or membership_business_today()
        return self.assign_subscription(
            member_id=member_id,
            plan_id=plan_id,
            start_date=effective_start,
            duration_value=duration_value,
            duration_unit=duration_unit,
            bonus_duration_value=bonus_duration_value,
            bonus_duration_unit=bonus_duration_unit,
            assignment_intent=ASSIGNMENT_INTENT_CONVERSION,
        )

    def change_subscription_plan(
        self,
        subscription_id: int,
        plan_id: int,
        start_date: date | None = None,
        duration_value: int | None = None,
        duration_unit: str | None = None,
        bonus_duration_value: int | None = None,
        bonus_duration_unit: str | None = None,
    ) -> SubscriptionResponse:
        """
        Administrative in-place correction on one subscription row (dates, duration, pricing).

        Tier changes on an effective membership must use ``convert_membership`` / assign with
        non-renew intent so the prior term is paused with preserved remaining days.
        """
        row = self._subscription_visible_or_raise(subscription_id)

        if row.status not in {"active", "expired"}:
            raise SubscriptionConflictError("Only active or expired subscriptions can change plan")

        today = membership_business_today()
        lifecycle = MembershipLifecycleService(self.db)
        try:
            lifecycle.lock_member_for_lifecycle(row.member_id)
            self._sync_expired_subscriptions_for_member(row.member_id, today, lifecycle=lifecycle)
        except InvalidLifecycleTransitionError as exc:
            if "Member not found" in str(exc):
                raise MemberNotFoundError("Member not found") from exc
            raise

        plan = self.repo.get_active_plan_by_id(plan_id)
        if not plan:
            raise PlanNotFoundError("Membership plan not found")

        row_is_effective = is_effective_active(
            status=row.status,
            start_date=row.start_date,
            end_date=row.end_date,
            today=today,
        )
        plan_tier_changed = plan_id != row.plan_id

        if plan_tier_changed and row_is_effective:
            raise SubscriptionConflictError(
                "Plan tier changes on an active membership require membership conversion"
            )

        other_effective = lifecycle.get_effective_active(row.member_id, today)
        if other_effective is not None and other_effective.id != row.id:
            raise SubscriptionConflictError(
                "Another effective membership is active; use conversion to add a new plan"
            )

        if row.status == "expired" and other_effective is not None and other_effective.id != row.id:
            raise SubscriptionConflictError("Cannot reactivate this subscription while another is effective")

        effective_start = start_date or row.start_date

        effective_duration_value = duration_value if duration_value is not None else plan.duration_months
        effective_duration_unit = duration_unit if duration_unit is not None else "months"
        effective_bonus_value, effective_bonus_unit = self._normalize_bonus(
            bonus_duration_value,
            bonus_duration_unit,
        )
        duration_label = self._format_combined_duration_label(
            effective_duration_value,
            effective_duration_unit,
            effective_bonus_value,
            effective_bonus_unit,
        )
        end_date = self._calculate_end_date_with_bonus(
            start_date=effective_start,
            duration_value=effective_duration_value,
            duration_unit=effective_duration_unit,
            bonus_duration_value=effective_bonus_value,
            bonus_duration_unit=effective_bonus_unit,
        )

        base_price = self._to_money(plan.base_price)
        tax_percent = self._to_money(plan.tax_percent)
        tax_amount = self._to_money(base_price * tax_percent / Decimal("100"))
        total_amount = self._to_money(base_price + tax_amount)

        row.plan_id = plan.id
        row.start_date = effective_start
        row.end_date = end_date
        row.duration_value = effective_duration_value
        row.duration_unit = effective_duration_unit
        row.bonus_duration_value = effective_bonus_value
        row.bonus_duration_unit = effective_bonus_unit
        row.duration_label = duration_label
        row.base_price = float(base_price)
        row.tax_percent = float(tax_percent)
        row.tax_amount = float(tax_amount)
        row.total_amount = float(total_amount)
        if row.status == "expired":
            if other_effective is not None and other_effective.id != row.id:
                raise SubscriptionConflictError("Cannot reactivate this subscription while another is effective")
            row.status = "active"

        invoice = self.invoice_repo.get_latest_invoice_by_subscription_id(subscription_id)
        if invoice:
            self._sync_pending_invoice_catalogue_placeholders(
                invoice,
                catalogue_total=total_amount,
                row=row,
            )
        else:
            row.payment_status = "pending"

        try:
            self.db.commit()
            row = self.repo.get_subscription_by_id(subscription_id)
            if not row:
                raise SubscriptionNotFoundError("Subscription not found")
        except SubscriptionNotFoundError:
            raise
        except Exception:
            self.db.rollback()
            raise

        # Plan change / renew to active → re-enable device access when membership is valid.
        self._sync_device_access_for_members({row.member_id})
        return self._to_subscription_response(row, duration_label_override=duration_label)

    def cancel_subscription(self, subscription_id: int) -> SubscriptionResponse:
        """
        Immediately cancel an active subscription and resume the paused predecessor (if any).

        Does not delete or alter historical invoice rows for this or paused subscriptions.
        """
        row = self._subscription_visible_or_raise(subscription_id)

        today = membership_business_today()
        lifecycle = MembershipLifecycleService(self.db)
        try:
            lifecycle.lock_member_for_lifecycle(row.member_id)
            self._sync_expired_subscriptions_for_member(row.member_id, today, lifecycle=lifecycle)
        except InvalidLifecycleTransitionError as exc:
            if "Member not found" in str(exc):
                raise MemberNotFoundError("Member not found") from exc
            raise

        if row.status == STATUS_CANCELLED:
            return self._to_subscription_response(row)

        if row.status != "active":
            raise InvalidLifecycleTransitionError("Only active subscriptions can be cancelled immediately")

        if not is_effective_active(
            status=row.status,
            start_date=row.start_date,
            end_date=row.end_date,
            today=today,
        ):
            raise InvalidLifecycleTransitionError(
                "Cancellation applies to the current effective active membership only"
            )

        try:
            lifecycle.cancel_active_subscription_and_continue(
                row,
                today=today,
                assume_lock_held=True,
            )
            self.db.commit()
            row = self.repo.get_subscription_by_id(subscription_id)
            if not row:
                raise SubscriptionNotFoundError("Subscription not found")
        except Exception:
            self.db.rollback()
            raise

        self._sync_device_access_for_members({row.member_id})
        return self._to_subscription_response(row)

    def get_member_subscriptions(self, member_id: int) -> list[SubscriptionResponse]:
        member = self.repo.get_member_by_id(member_id)
        if not member:
            raise MemberNotFoundError("Member not found")

        rows = self.repo.list_member_subscriptions(member_id)
        return [self._to_subscription_response(row) for row in rows]

    def get_expiring_subscriptions(self, days: int, page: int, page_size: int) -> ExpiringResult:
        today = date.today()
        limit_date = today + timedelta(days=days)

        rows, total_items = self.repo.list_expiring_subscriptions(
            from_date=today,
            to_date=limit_date,
            page=page,
            page_size=page_size,
        )

        return ExpiringResult(
            items=[self._to_subscription_response(row) for row in rows],
            total_items=total_items,
        )

    def build_expiring_subscriptions_xlsx(self, days: int) -> bytes:
        """Excel export of all active subscriptions ending within the lookahead window."""
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

        today = date.today()
        limit_date = today + timedelta(days=days)
        rows, _total = self.repo.list_expiring_subscriptions(
            from_date=today,
            to_date=limit_date,
            page=1,
            page_size=10_000,
        )

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Expiring"

        headers = [
            "Member ID",
            "Member Name",
            "Mobile",
            "Plan",
            "Duration",
            "Start Date",
            "End Date",
            "Days Remaining",
            "Payment Status",
        ]
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="B91C1C")
        thin = Border(
            left=Side(style="thin", color="D1D5DB"),
            right=Side(style="thin", color="D1D5DB"),
            top=Side(style="thin", color="D1D5DB"),
            bottom=Side(style="thin", color="D1D5DB"),
        )

        for col_index, header in enumerate(headers, start=1):
            cell = sheet.cell(row=1, column=col_index, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin

        for row_index, row in enumerate(rows, start=2):
            member = row.member
            days_remaining = (row.end_date - today).days
            values = [
                row.member_id,
                member.full_name if member else "",
                (member.mobile_number if member else "") or "",
                row.plan.name if row.plan else "",
                self._resolve_duration_label(row),
                row.start_date.isoformat(),
                row.end_date.isoformat(),
                days_remaining,
                row.payment_status,
            ]
            for col_index, value in enumerate(values, start=1):
                cell = sheet.cell(row=row_index, column=col_index, value=value)
                cell.border = thin
                cell.alignment = Alignment(vertical="center")

        widths = [12, 24, 16, 28, 16, 14, 14, 14, 16]
        from openpyxl.utils import get_column_letter

        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width

        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _to_subscription_response(
        self,
        row: MembershipSubscription,
        duration_label_override: str | None = None,
    ) -> SubscriptionResponse:
        plan = row.plan
        duration_label = duration_label_override or self._resolve_duration_label(row)

        def _iso(dt) -> str | None:
            if dt is None:
                return None
            return dt.isoformat()

        return SubscriptionResponse(
            id=row.id,
            member_id=row.member_id,
            member_name=row.member.full_name if row.member else None,
            plan_id=row.plan_id,
            plan_family=plan.family_name.upper(),
            plan_variant=plan.variant_name,
            plan_label=plan.name,
            duration_label=duration_label,
            duration_value=row.duration_value,
            duration_unit=row.duration_unit,
            bonus_duration_value=row.bonus_duration_value,
            bonus_duration_unit=row.bonus_duration_unit,
            start_date=row.start_date,
            end_date=row.end_date,
            status=row.status,
            base_price=float(row.base_price),
            tax_percent=float(row.tax_percent),
            tax_amount=float(row.tax_amount),
            total_amount=float(row.total_amount),
            payment_status=row.payment_status,
            paused_at=_iso(getattr(row, "paused_at", None)),
            resumed_at=_iso(getattr(row, "resumed_at", None)),
            remaining_days=getattr(row, "remaining_days", None),
            resume_after_subscription_id=getattr(row, "resume_after_subscription_id", None),
            assignment_intent=getattr(row, "assignment_intent", None),
        )

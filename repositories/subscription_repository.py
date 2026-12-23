"""
Subscription repository for plan catalog and assignment queries.
"""

from datetime import date

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.orm import Session, joinedload

from core.config import settings
from core.member_visibility import apply_member_visibility_to_statement
from models import Member, MembershipPlan, MembershipSubscription


class SubscriptionRepository:
    """Repository for membership plan and subscription persistence operations."""

    def __init__(self, db: Session, *, viewer_role: str | None = None):
        self.db = db
        self.viewer_role = viewer_role

    def get_active_plan_by_id(self, plan_id: int) -> MembershipPlan | None:
        statement = select(MembershipPlan).where(
            MembershipPlan.id == plan_id,
            MembershipPlan.is_active.is_(True),
        )
        return self.db.execute(statement).scalar_one_or_none()

    def get_plan_by_id(self, plan_id: int) -> MembershipPlan | None:
        statement = select(MembershipPlan).where(MembershipPlan.id == plan_id)
        return self.db.execute(statement).scalar_one_or_none()

    def list_active_plans(self) -> list[MembershipPlan]:
        statement = select(MembershipPlan).where(MembershipPlan.is_active.is_(True)).order_by(
            MembershipPlan.family_name.asc(),
            MembershipPlan.duration_months.asc(),
            MembershipPlan.id.asc(),
        )
        return self.db.execute(statement).scalars().all()

    def get_member_by_id(self, member_id: int) -> Member | None:
        statement = select(Member).where(Member.id == member_id, Member.deleted_at.is_(None))
        statement = apply_member_visibility_to_statement(statement, self.viewer_role)
        return self.db.execute(statement).scalar_one_or_none()

    def get_overlapping_active_subscription(
        self,
        member_id: int,
        start_date: date,
    ) -> MembershipSubscription | None:
        statement = select(MembershipSubscription).where(
            MembershipSubscription.member_id == member_id,
            MembershipSubscription.status == "active",
            MembershipSubscription.end_date >= start_date,
        )
        return self.db.execute(statement).scalar_one_or_none()

    def create_subscription(self, subscription: MembershipSubscription) -> MembershipSubscription:
        self.db.add(subscription)
        self.db.flush()
        self.db.refresh(subscription)
        return subscription

    def delete_subscriptions_for_member(self, member_id: int) -> int:
        """Permanently delete all subscriptions for a member. Returns deleted count."""
        statement = select(MembershipSubscription).where(MembershipSubscription.member_id == member_id)
        rows = self.db.execute(statement).scalars().all()
        count = len(rows)
        for row in rows:
            self.db.delete(row)
        self.db.flush()
        return count

    def get_subscription_by_id(self, subscription_id: int) -> MembershipSubscription | None:
        statement = (
            select(MembershipSubscription)
            .options(
                joinedload(MembershipSubscription.member),
                joinedload(MembershipSubscription.plan),
            )
            .where(MembershipSubscription.id == subscription_id)
        )
        return self.db.execute(statement).scalar_one_or_none()

    def list_member_subscriptions(self, member_id: int) -> list[MembershipSubscription]:
        statement = (
            select(MembershipSubscription)
            .where(MembershipSubscription.member_id == member_id)
            .order_by(MembershipSubscription.start_date.desc(), MembershipSubscription.id.desc())
        )
        return self.db.execute(statement).scalars().all()

    def list_subscriptions_for_member_ids(self, member_ids: list[int]) -> list[MembershipSubscription]:
        if not member_ids:
            return []

        statement = (
            select(MembershipSubscription)
            .options(joinedload(MembershipSubscription.plan))
            .where(MembershipSubscription.member_id.in_(member_ids))
        )
        return list(self.db.execute(statement).unique().scalars().all())

    def list_expiring_subscriptions(
        self,
        *,
        from_date: date,
        to_date: date,
        page: int,
        page_size: int,
    ) -> tuple[list[MembershipSubscription], int]:
        filters = and_(
            MembershipSubscription.status == "active",
            MembershipSubscription.end_date >= from_date,
            MembershipSubscription.end_date <= to_date,
        )

        query: Select[tuple[MembershipSubscription]] = apply_member_visibility_to_statement(
            select(MembershipSubscription)
            .join(Member, Member.id == MembershipSubscription.member_id)
            .options(
                joinedload(MembershipSubscription.member),
                joinedload(MembershipSubscription.plan),
            )
            .where(filters, Member.deleted_at.is_(None))
            .order_by(MembershipSubscription.end_date.asc(), MembershipSubscription.id.asc()),
            self.viewer_role,
        )
        count_query = apply_member_visibility_to_statement(
            select(func.count(MembershipSubscription.id))
            .join(Member, Member.id == MembershipSubscription.member_id)
            .where(filters, Member.deleted_at.is_(None)),
            self.viewer_role,
        )

        total_items = self.db.execute(count_query).scalar_one()
        subscriptions = (
            self.db.execute(query.offset((page - 1) * page_size).limit(page_size)).scalars().all()
        )
        return subscriptions, total_items

    def list_expired_subscriptions(self, today: date) -> list[MembershipSubscription]:
        statement = select(MembershipSubscription).where(
            MembershipSubscription.end_date < today,
            MembershipSubscription.status == "active",
            MembershipSubscription.start_date <= today,
        )
        return self.db.execute(statement).scalars().all()

    def list_expired_subscriptions_for_member(self, member_id: int, today: date) -> list[MembershipSubscription]:
        statement = (
            select(MembershipSubscription)
            .where(
                MembershipSubscription.member_id == member_id,
                MembershipSubscription.end_date < today,
                MembershipSubscription.status == "active",
                MembershipSubscription.start_date <= today,
            )
            .order_by(MembershipSubscription.id.asc())
        )
        return list(self.db.execute(statement).scalars().all())

    def list_scheduled_ready(self, member_id: int, today: date) -> list[MembershipSubscription]:
        statement = (
            select(MembershipSubscription)
            .where(
                MembershipSubscription.member_id == member_id,
                MembershipSubscription.status == "scheduled",
                MembershipSubscription.start_date <= today,
            )
            .order_by(MembershipSubscription.start_date.asc(), MembershipSubscription.id.asc())
        )
        return list(self.db.execute(statement).scalars().all())

    def list_paused_waiting_for_subscription(self, subscription_id: int) -> list[MembershipSubscription]:
        statement = (
            select(MembershipSubscription)
            .where(
                MembershipSubscription.status == "paused",
                MembershipSubscription.resume_after_subscription_id == subscription_id,
            )
            .order_by(
                MembershipSubscription.paused_at.asc(),
                MembershipSubscription.created_at.asc(),
                MembershipSubscription.id.asc(),
            )
        )
        return list(self.db.execute(statement).scalars().all())

    def list_scheduled_waiting_for_subscription(self, subscription_id: int) -> list[MembershipSubscription]:
        statement = (
            select(MembershipSubscription)
            .where(
                MembershipSubscription.status == "scheduled",
                MembershipSubscription.resume_after_subscription_id == subscription_id,
            )
            .order_by(
                MembershipSubscription.start_date.asc(),
                MembershipSubscription.created_at.asc(),
                MembershipSubscription.id.asc(),
            )
        )
        return list(self.db.execute(statement).scalars().all())

    def list_scheduled_successors_for_predecessor_ids(
        self,
        predecessor_ids: list[int],
    ) -> list[MembershipSubscription]:
        """Batch: scheduled subscriptions waiting on any of the given predecessor IDs."""
        if not predecessor_ids:
            return []
        statement = (
            select(MembershipSubscription)
            .where(
                MembershipSubscription.status == "scheduled",
                MembershipSubscription.resume_after_subscription_id.in_(predecessor_ids),
            )
            .order_by(
                MembershipSubscription.resume_after_subscription_id.asc(),
                MembershipSubscription.start_date.asc(),
                MembershipSubscription.id.asc(),
            )
        )
        return list(self.db.execute(statement).scalars().all())

    def list_orphan_scheduled_ready(self, member_id: int, today: date) -> list[MembershipSubscription]:
        """Scheduled rows without a queue predecessor, eligible by original start date (legacy)."""
        statement = (
            select(MembershipSubscription)
            .where(
                MembershipSubscription.member_id == member_id,
                MembershipSubscription.status == "scheduled",
                MembershipSubscription.resume_after_subscription_id.is_(None),
                MembershipSubscription.start_date <= today,
            )
            .order_by(
                MembershipSubscription.start_date.asc(),
                MembershipSubscription.created_at.asc(),
                MembershipSubscription.id.asc(),
            )
        )
        return list(self.db.execute(statement).scalars().all())

    def member_has_active_membership(self, member_id: int, today: date) -> bool:
        """True when the member has a currently effective active subscription."""
        statement = (
            select(MembershipSubscription.id)
            .where(
                MembershipSubscription.member_id == member_id,
                MembershipSubscription.status == "active",
                MembershipSubscription.start_date <= today,
                MembershipSubscription.end_date >= today,
            )
            .limit(1)
        )
        return self.db.execute(statement).scalar_one_or_none() is not None

    def _member_has_active_membership_exists(self, today: date):
        """Correlated EXISTS: member has effective active subscription on ``today``."""
        return (
            select(MembershipSubscription.id)
            .where(
                MembershipSubscription.member_id == Member.id,
                MembershipSubscription.status == "active",
                MembershipSubscription.start_date <= today,
                MembershipSubscription.end_date >= today,
            )
            .limit(1)
            .correlate(Member)
            .exists()
        )

    def list_member_ids_needing_device_disable(self, today: date) -> set[int]:
        """
        Members without effective membership who are not already persisted as Group 2 denied.

        Skips only when both ``device_access_enabled`` is False and ``device_access_grp`` is
        the configured denied group. NULL in either field is treated as a mismatch (still a
        candidate). Used by nightly cron to avoid re-queueing Grp=2 every night.
        """
        has_active = self._member_has_active_membership_exists(today)
        grp_denied = settings.device_access_group_denied
        not_fully_denied = or_(
            Member.device_access_enabled.is_not(False),
            Member.device_access_grp.is_(None),
            Member.device_access_grp != grp_denied,
        )
        statement = select(Member.id).where(
            Member.deleted_at.is_(None),
            Member.status == "active",
            ~has_active,
            not_fully_denied,
        )
        return set(self.db.execute(statement).scalars().all())

    def list_member_ids_needing_device_enable(self, today: date) -> set[int]:
        """
        Members with effective active membership whose device access is not marked enabled.

        Repairs one-sided nightly disable reconciliation when access was wrongly revoked.
        """
        has_active = self._member_has_active_membership_exists(today)
        statement = select(Member.id).where(
            Member.deleted_at.is_(None),
            Member.status == "active",
            has_active,
            or_(Member.device_access_enabled.is_(None), Member.device_access_enabled.is_(False)),
        )
        return set(self.db.execute(statement).scalars().all())

    def list_member_ids_deactivated_with_effective_membership(self, today: date) -> list[int]:
        """
        Active members with effective membership today who are known deactivated on device.

        Known deactivated: ``device_access_enabled`` is False and/or ``device_access_grp`` is the
        denied group. Members with both fields unknown (NULL) are excluded.

        Used by the morning reactivation job (recovery sweep).
        """
        has_active = self._member_has_active_membership_exists(today)
        grp_denied = settings.device_access_group_denied
        known_deactivated = or_(
            Member.device_access_enabled.is_(False),
            Member.device_access_grp == grp_denied,
        )
        statement = (
            select(Member.id)
            .where(
                Member.deleted_at.is_(None),
                Member.status == "active",
                has_active,
                known_deactivated,
            )
            .order_by(Member.id.asc())
        )
        return list(self.db.execute(statement).scalars().all())

    def list_member_ids_for_device_access_reconciliation(self, today: date) -> set[int]:
        """
        Members whose persisted device-access fields disagree with membership entitlement.

        Bidirectional: entitled → Group 1, not entitled → Group 2. Never skips a member
        solely because ``device_access_enabled`` is already false (or true).
        """
        has_active = self._member_has_active_membership_exists(today)
        grp_active = settings.device_access_group_active
        grp_denied = settings.device_access_group_denied
        matches_entitled_device = and_(
            Member.device_access_enabled.is_(True),
            Member.device_access_grp == grp_active,
        )
        matches_denied_device = and_(
            Member.device_access_enabled.is_(False),
            Member.device_access_grp == grp_denied,
        )
        statement = select(Member.id).where(
            Member.deleted_at.is_(None),
            Member.status == "active",
            or_(
                and_(has_active, ~matches_entitled_device),
                and_(~has_active, ~matches_denied_device),
            ),
        )
        return set(self.db.execute(statement).scalars().all())

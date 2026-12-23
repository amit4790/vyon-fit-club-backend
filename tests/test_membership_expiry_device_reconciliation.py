"""Regression tests for inclusive expiry, future assignments, and bidirectional device reconciliation."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from core.membership_business_date import MEMBERSHIP_BUSINESS_TIMEZONE, membership_business_today
from core.membership_lifecycle import (
    ASSIGNMENT_INTENT_NEW,
    ASSIGNMENT_INTENT_RENEW,
    STATUS_ACTIVE,
    STATUS_PAUSED,
    STATUS_SCHEDULED,
)
from database import Base
from models import DeviceCommand, Invoice, Member, MembershipPlan, MembershipSubscription, PushDevice
from models.device_command import CommandStatus
from repositories.subscription_repository import SubscriptionRepository
from services.membership_lifecycle_service import MembershipLifecycleService
from services.subscription_service import SubscriptionService

_IST = MEMBERSHIP_BUSINESS_TIMEZONE

_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
    PushDevice.__table__,
    DeviceCommand.__table__,
]


def _seed_push_registration(db: Session, member_id: int, serial: str = "TBS2254700504") -> None:
    db.add(PushDevice(serial_number=serial, is_active=True))
    db.add(
        DeviceCommand(
            command_id=f"reg-{member_id}",
            device_serial=serial,
            command=f"C:1:DATA USER PIN={member_id}\tName=x\tPri=0\tGroup=1",
            status=CommandStatus.COMPLETED,
            completed_at=datetime.now(timezone.utc),
        )
    )
    db.commit()


@pytest.fixture()
def db() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=_TABLES)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _seed(db: Session) -> tuple[Member, MembershipPlan]:
    member = Member(
        full_name="Fazil Scenario",
        mobile_number="9900000232",
        joined_at=date(2026, 1, 1),
        status="active",
        device_sync_status="synced",
        device_access_enabled=True,
        device_access_grp=settings.device_access_group_active,
    )
    plan = MembershipPlan(
        name="Monthly",
        family_name="MONTHLY",
        variant_name="Standard",
        duration_months=1,
        duration_days=30,
        duration_label="1 Month",
        base_price=1000,
        tax_percent=18,
        total_price=1180,
        price=1180,
        is_active=True,
    )
    db.add_all([member, plan])
    db.commit()
    db.refresh(member)
    db.refresh(plan)
    return member, plan


def _active_sub(
    *,
    member_id: int,
    plan_id: int,
    start: date,
    end: date,
) -> MembershipSubscription:
    return MembershipSubscription(
        member_id=member_id,
        plan_id=plan_id,
        start_date=start,
        end_date=end,
        status=STATUS_ACTIVE,
        payment_status="paid",
        base_price=1000,
        tax_percent=18,
        tax_amount=180,
        total_amount=1180,
        duration_value=1,
        duration_unit="months",
    )


class TestInclusiveExpiry:
    def test_end_date_remains_effective_on_last_day(self, db: Session):
        member, plan = _seed(db)
        business_today = date(2026, 12, 23)
        sub = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=date(2026, 11, 24),
            end=date(2026, 12, 23),
        )
        db.add(sub)
        db.commit()

        repo = SubscriptionRepository(db)
        assert repo.member_has_active_membership(member.id, business_today) is True
        assert repo.list_expired_subscriptions(business_today) == []

        next_day = date(2026, 12, 24)
        assert repo.member_has_active_membership(member.id, next_day) is False
        expired = repo.list_expired_subscriptions(next_day)
        assert len(expired) == 1
        assert expired[0].id == sub.id


class TestFutureDatedNewAssignment:
    def test_does_not_pause_current_or_disable_device(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        business_today = date(2026, 12, 22)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: business_today,
        )

        current = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=date(2026, 11, 24),
            end=date(2026, 12, 23),
        )
        db.add(current)
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            new_sub, _ = SubscriptionService(db).assign_subscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=date(2026, 12, 24),
                duration_value=1,
                duration_unit="months",
                assignment_intent=ASSIGNMENT_INTENT_NEW,
            )

        db.refresh(current)
        assert current.status == STATUS_ACTIVE
        assert new_sub.status == STATUS_SCHEDULED
        assert new_sub.start_date == date(2026, 12, 24)

        scheduled_row = db.get(MembershipSubscription, new_sub.id)
        assert scheduled_row is not None
        assert scheduled_row.resume_after_subscription_id == current.id

        disable_calls = [
            c
            for c in mock_push.set_member_access_on_devices.call_args_list
            if c.kwargs.get("enabled") is False
        ]
        assert not disable_calls

    def test_same_day_new_still_pauses_predecessor(self, db: Session, monkeypatch):
        """Non-regression: immediate NEW assignment still supersedes via pause."""
        member, plan = _seed(db)
        business_today = date(2026, 12, 22)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: business_today,
        )

        current = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=date(2026, 11, 1),
            end=date(2026, 12, 31),
        )
        db.add(current)
        db.commit()

        new_sub, _ = SubscriptionService(db).assign_subscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=business_today,
            assignment_intent=ASSIGNMENT_INTENT_NEW,
        )
        db.refresh(current)
        assert current.status == STATUS_PAUSED
        assert current.resume_after_subscription_id == new_sub.id
        assert new_sub.status == STATUS_ACTIVE


class TestMorningVsNightlyJobs:
    def test_nightly_does_not_restore_when_false_but_entitled(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        business_today = date(2026, 12, 24)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: business_today,
        )

        predecessor = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=date(2026, 11, 24),
            end=date(2026, 12, 23),
        )
        successor = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date(2026, 12, 24),
            end_date=date(2027, 1, 23),
            status=STATUS_SCHEDULED,
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
            duration_value=1,
            duration_unit="months",
            resume_after_subscription_id=None,
        )
        db.add_all([predecessor, successor])
        db.commit()
        successor.resume_after_subscription_id = predecessor.id
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            result = SubscriptionService(db).run_nightly_expired_membership_sync()

        db.refresh(predecessor)
        db.refresh(successor)
        assert predecessor.status == "expired"
        assert successor.status == STATUS_ACTIVE
        for call in mock_push.set_member_access_on_devices.call_args_list:
            assert call.kwargs.get("enabled") is not True

    def test_morning_restores_access_when_false_but_entitled(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        business_today = date(2026, 12, 24)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: business_today,
        )
        predecessor = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=date(2026, 11, 24),
            end=date(2026, 12, 23),
        )
        predecessor.status = "expired"
        successor = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date(2026, 12, 24),
            end_date=date(2027, 1, 23),
            status=STATUS_ACTIVE,
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
            duration_value=1,
            duration_unit="months",
        )
        db.add_all([predecessor, successor])
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        db.commit()
        _seed_push_registration(db, member.id)

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_morning_device_access_reactivation()

        mock_push.set_member_access_on_devices.assert_called_with(
            member.id,
            member.full_name,
            enabled=True,
        )

    def test_skips_device_commands_when_state_already_matches(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        today = date.today()
        sub = _active_sub(member_id=member.id, plan_id=plan.id, start=today - timedelta(days=5), end=today + timedelta(days=10))
        db.add(sub)
        member.device_access_enabled = True
        member.device_access_grp = settings.device_access_group_active
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db)._sync_device_access_for_members({member.id})

        mock_push.set_member_access_on_devices.assert_not_called()


class TestPausedAndScheduledBehaviour:
    def test_renew_future_still_scheduled_without_pause(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        business_today = date(2026, 6, 1)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: business_today,
        )
        current_end = business_today + timedelta(days=20)
        current = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=business_today - timedelta(days=10),
            end=current_end,
        )
        db.add(current)
        db.commit()

        renew, _ = SubscriptionService(db).assign_subscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=business_today,
            assignment_intent=ASSIGNMENT_INTENT_RENEW,
        )
        db.refresh(current)
        assert current.status == STATUS_ACTIVE
        assert renew.status == STATUS_SCHEDULED
        assert renew.start_date == current_end + timedelta(days=1)

    def test_resolve_initial_status_schedules_any_intent_when_future(self, db: Session):
        lifecycle = MembershipLifecycleService(db)
        future = date.today() + timedelta(days=3)
        assert (
            lifecycle.resolve_initial_status(
                intent=ASSIGNMENT_INTENT_NEW,
                start_date=future,
                today=date.today(),
            )
            == STATUS_SCHEDULED
        )


class TestMembershipBusinessDateTimezone:
    def test_ist_date_before_utc_midnight(self):
        # 2026-12-23 18:30 UTC = 2026-12-24 00:00 IST
        moment = datetime(2026, 12, 23, 18, 30, tzinfo=timezone.utc)
        assert membership_business_today(moment=moment) == date(2026, 12, 24)

    def test_ist_same_calendar_day_as_local_noon(self):
        moment = datetime(2026, 12, 23, 6, 0, tzinfo=_IST)
        assert membership_business_today(moment=moment) == date(2026, 12, 23)


def _old_and_scheduled_successor(
    db: Session,
    *,
    member: Member,
    plan: MembershipPlan,
) -> tuple[MembershipSubscription, MembershipSubscription]:
    predecessor = _active_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=date(2026, 11, 24),
        end=date(2026, 12, 23),
    )
    successor = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date(2026, 12, 24),
        end_date=date(2027, 1, 23),
        status=STATUS_SCHEDULED,
        payment_status="paid",
        base_price=1000,
        tax_percent=18,
        tax_amount=180,
        total_amount=1180,
        duration_value=1,
        duration_unit="months",
    )
    db.add_all([predecessor, successor])
    db.commit()
    successor.resume_after_subscription_id = predecessor.id
    db.commit()
    db.refresh(predecessor)
    db.refresh(successor)
    return predecessor, successor


class TestMandatoryRenewalSuccessorDeviceLifecycle:
    """Acceptance: renewal/successor must retain or restore Group 1 through D and D+1."""

    def test_dec_23_reconciliation_keeps_group_1_while_old_term_effective(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        dec_23 = date(2026, 12, 23)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: dec_23,
        )
        _old_and_scheduled_successor(db, member=member, plan=plan)
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        db.commit()

        repo = SubscriptionRepository(db)
        assert repo.member_has_active_membership(member.id, dec_23) is True
        assert member.id in repo.list_member_ids_deactivated_with_effective_membership(dec_23)
        _seed_push_registration(db, member.id)

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_morning_device_access_reactivation()

        mock_push.set_member_access_on_devices.assert_called_once_with(
            member.id,
            member.full_name,
            enabled=True,
        )

    def test_dec_24_nightly_activates_successor_without_group_1(
        self, db: Session, monkeypatch
    ):
        member, plan = _seed(db)
        dec_24 = date(2026, 12, 24)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: dec_24,
        )
        predecessor, successor = _old_and_scheduled_successor(db, member=member, plan=plan)
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            result = SubscriptionService(db).run_nightly_expired_membership_sync()

        db.refresh(predecessor)
        db.refresh(successor)
        assert predecessor.status == "expired"
        assert successor.status == STATUS_ACTIVE
        assert SubscriptionRepository(db).member_has_active_membership(member.id, dec_24) is True
        assert result["subscriptions_marked_expired"] == 1
        for call in mock_push.set_member_access_on_devices.call_args_list:
            assert call.kwargs.get("enabled") is not True

    def test_dec_24_morning_restores_group_1_from_group_2(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        dec_24 = date(2026, 12, 24)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: dec_24,
        )
        predecessor, successor = _old_and_scheduled_successor(db, member=member, plan=plan)
        predecessor.status = "expired"
        successor.status = STATUS_ACTIVE
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        db.commit()
        _seed_push_registration(db, member.id)

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_morning_device_access_reactivation()

        mock_push.set_member_access_on_devices.assert_called_with(
            member.id,
            member.full_name,
            enabled=True,
        )

    def test_repeat_morning_does_not_queue_duplicate_group_1(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        dec_24 = date(2026, 12, 24)
        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: dec_24,
        )
        predecessor, successor = _old_and_scheduled_successor(db, member=member, plan=plan)
        predecessor.status = "expired"
        successor.status = STATUS_ACTIVE
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        _seed_push_registration(db, member.id)
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_morning_device_access_reactivation()
            assert mock_push.set_member_access_on_devices.call_count == 1

            member.device_access_enabled = True
            member.device_access_grp = settings.device_access_group_active
            db.commit()

            SubscriptionService(db).run_morning_device_access_reactivation()

        assert mock_push.set_member_access_on_devices.call_count == 1

    def test_renew_assignment_dec_23_then_dec_24_device_lifecycle(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        dec_22 = date(2026, 12, 22)
        dec_23 = date(2026, 12, 23)
        dec_24 = date(2026, 12, 24)

        current = _active_sub(
            member_id=member.id,
            plan_id=plan.id,
            start=date(2026, 11, 24),
            end=date(2026, 12, 23),
        )
        db.add(current)
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()

        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            monkeypatch.setattr(
                "services.subscription_service.membership_business_today",
                lambda **_: dec_22,
            )
            renew, _ = SubscriptionService(db).assign_subscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=dec_22,
                assignment_intent=ASSIGNMENT_INTENT_RENEW,
            )
            db.refresh(current)
            assert current.status == STATUS_ACTIVE
            assert renew.status == STATUS_SCHEDULED
            assert renew.start_date == dec_24

            mock_push.reset_mock()
            monkeypatch.setattr(
                "services.subscription_service.membership_business_today",
                lambda **_: dec_23,
            )
            member.device_access_enabled = False
            member.device_access_grp = settings.device_access_group_denied
            db.commit()
            _seed_push_registration(db, member.id)
            SubscriptionService(db).run_morning_device_access_reactivation()
            mock_push.set_member_access_on_devices.assert_called_once_with(
                member.id,
                member.full_name,
                enabled=True,
            )

            mock_push.reset_mock()
            monkeypatch.setattr(
                "services.subscription_service.membership_business_today",
                lambda **_: dec_24,
            )
            SubscriptionService(db).run_nightly_expired_membership_sync()
            renew_row = db.get(MembershipSubscription, renew.id)
            assert renew_row is not None
            assert renew_row.status == STATUS_ACTIVE
            for call in mock_push.set_member_access_on_devices.call_args_list:
                assert call.kwargs.get("enabled") is not True

            mock_push.reset_mock()
            SubscriptionService(db).run_morning_device_access_reactivation()
            mock_push.set_member_access_on_devices.assert_called_with(
                member.id,
                member.full_name,
                enabled=True,
            )


class TestDeviceAccessEntitlementMatching:
    def test_entitled_true_enabled_null_grp_not_matched(self):
        member = Member(
            full_name="Unknown Grp",
            mobile_number="9900000991",
            joined_at=date(2026, 1, 1),
            status="active",
            device_sync_status="synced",
        )
        member.device_access_enabled = True
        member.device_access_grp = None
        assert (
            SubscriptionService._member_device_access_matches_entitlement(member, enabled=True)
            is False
        )

    def test_not_entitled_false_enabled_null_grp_not_matched(self):
        member = Member(
            full_name="Unknown Grp Denied",
            mobile_number="9900000992",
            joined_at=date(2026, 1, 1),
            status="active",
            device_sync_status="synced",
        )
        member.device_access_enabled = False
        member.device_access_grp = None
        assert (
            SubscriptionService._member_device_access_matches_entitlement(member, enabled=False)
            is False
        )

    def test_both_fields_set_after_ack_counts_as_matched(self):
        member = Member(
            full_name="Acked",
            mobile_number="9900000993",
            joined_at=date(2026, 1, 1),
            status="active",
            device_sync_status="synced",
        )
        member.device_access_enabled = True
        member.device_access_grp = settings.device_access_group_active
        assert (
            SubscriptionService._member_device_access_matches_entitlement(member, enabled=True)
            is True
        )


class TestPushUserRegistrationGuard:
    def test_without_data_user_registration_skips_queue(self, db: Session):
        member, _ = _seed(db)
        db.add(PushDevice(serial_number="TBS2254700504", is_active=True))
        db.commit()
        from services.push_device_service import PushDeviceService

        assert (
            PushDeviceService(db).set_member_access_on_devices(
                member.id, member.full_name, enabled=True
            )
            == []
        )

    def test_idempotent_after_ack_updates_both_fields(self, db: Session, monkeypatch):
        member, plan = _seed(db)
        member.device_access_enabled = True
        member.device_access_grp = None
        db.add(
            _active_sub(
                member_id=member.id,
                plan_id=plan.id,
                start=date.today() - timedelta(days=1),
                end=date.today() + timedelta(days=10),
            )
        )
        db.commit()
        _seed_push_registration(db, member.id)

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db)._sync_device_access_for_members(
                {member.id},
                direction="reactivate_only",
            )
            assert mock_push.set_member_access_on_devices.call_count == 1

            member.device_access_grp = settings.device_access_group_active
            db.commit()

            SubscriptionService(db)._sync_device_access_for_members(
                {member.id},
                direction="reactivate_only",
            )

        assert mock_push.set_member_access_on_devices.call_count == 1


class TestRepositoryReconciliationCandidates:
    def test_enable_candidates_include_false_with_active_plan(self, db: Session):
        member, plan = _seed(db)
        today = date.today()
        db.add(
            _active_sub(
                member_id=member.id,
                plan_id=plan.id,
                start=today - timedelta(days=1),
                end=today + timedelta(days=10),
            )
        )
        member.device_access_enabled = False
        db.commit()

        repo = SubscriptionRepository(db)
        assert member.id in repo.list_member_ids_needing_device_enable(today)
        assert member.id not in repo.list_member_ids_needing_device_disable(today)
        assert member.id in repo.list_member_ids_for_device_access_reconciliation(today)

    def test_mismatch_when_entitled_but_grp_denied_while_flag_true(self, db: Session):
        member, plan = _seed(db)
        today = date.today()
        db.add(
            _active_sub(
                member_id=member.id,
                plan_id=plan.id,
                start=today - timedelta(days=1),
                end=today + timedelta(days=10),
            )
        )
        member.device_access_enabled = True
        member.device_access_grp = settings.device_access_group_denied
        db.commit()

        repo = SubscriptionRepository(db)
        assert member.id in repo.list_member_ids_for_device_access_reconciliation(today)
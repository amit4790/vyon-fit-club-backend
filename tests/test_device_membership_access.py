"""Tests for membership expiry → device access via Grp=2 / Grp=1 (Pri=0)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from database import Base
from models import DeviceCommand, Member, MembershipPlan, MembershipSubscription, PushDevice
from models.device_command import CommandStatus
from repositories.subscription_repository import SubscriptionRepository
from services.push_device_service import PushDeviceService, UserSyncCommand
from services.subscription_service import SubscriptionService


_DEVICE_ACCESS_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    PushDevice.__table__,
    DeviceCommand.__table__,
]


@pytest.fixture()
def db() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=_DEVICE_ACCESS_TABLES)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _seed_member_and_plan(db: Session) -> tuple[Member, MembershipPlan]:
    member = Member(
        full_name="Test Member",
        mobile_number="9876543210",
        joined_at=date.today() - timedelta(days=30),
        status="active",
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


def _seed_push_registration(
    db: Session,
    *,
    member_id: int,
    serial: str = "TBS2254700504",
) -> None:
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


class TestMemberAccessUserInfoCommands:
    def test_deactivate_grp2_no_empty_passwd(self):
        cmd = UserSyncCommand.build_member_access_userinfo_command(
            command_id=42,
            pin="15",
            name="Expired Member",
            access_active=False,
        )
        assert "Pri=0" in cmd
        assert f"Grp={settings.device_access_group_denied}" in cmd
        assert "Pri=1" not in cmd
        assert "Passwd=" not in cmd
        assert f"TZ={settings.device_userinfo_tz}" in cmd
        assert f"Verify={settings.device_userinfo_verify}" in cmd
        assert cmd.startswith("C:42:DATA UPDATE USERINFO")

    def test_restore_grp1(self):
        cmd = UserSyncCommand.build_member_access_userinfo_command(
            command_id=7,
            pin="15",
            name="Active Member",
            access_active=True,
        )
        assert f"Grp={settings.device_access_group_active}" in cmd
        assert "Pri=0" in cmd

    def test_includes_card_when_present(self):
        cmd = UserSyncCommand.build_member_access_userinfo_command(
            command_id=1,
            pin="242",
            name="Karishma Sharma",
            access_active=True,
            card="12345",
        )
        assert "Card=12345" in cmd

    def test_update_userinfo_omits_blank_password(self):
        cmd = UserSyncCommand.build_update_userinfo_command(
            command_id=3,
            pin="9",
            name="Trainer",
            privilege=0,
            password="",
        )
        assert "Passwd=" not in cmd

    def test_update_userinfo_includes_password_when_set(self):
        cmd = UserSyncCommand.build_update_userinfo_command(
            command_id=3,
            pin="9",
            name="Admin",
            privilege=14,
            password="9999",
        )
        assert "Passwd=9999" in cmd


class TestAckMemberAccessGrp:
    def test_grp2_sets_disabled(self, db: Session):
        member, _ = _seed_member_and_plan(db)
        member.device_access_enabled = True
        db.commit()

        svc = PushDeviceService(db)
        command = DeviceCommand(
            device_serial="TBS2254700504",
            command_id="99",
            command=(
                f"C:99:DATA UPDATE USERINFO PIN={member.id}\tName=x\t"
                f"Pri=0\tGrp=2\tTZ={settings.device_userinfo_tz}\tVerify=-1"
            ),
            status="executing",
        )
        svc._apply_member_sync_status_from_ack(command, success=True)  # noqa: SLF001
        assert member.device_access_enabled is False
        assert member.device_access_grp == 2

    def test_grp1_pri0_sets_enabled(self, db: Session):
        member, _ = _seed_member_and_plan(db)
        db.commit()

        svc = PushDeviceService(db)
        command = DeviceCommand(
            device_serial="TBS2254700504",
            command_id="100",
            command=(
                f"C:100:DATA UPDATE USERINFO PIN={member.id}\tName=x\t"
                f"Pri=0\tGrp=1\tTZ={settings.device_userinfo_tz}\tVerify=-1"
            ),
            status="executing",
        )
        svc._apply_member_sync_status_from_ack(command, success=True)  # noqa: SLF001
        assert member.device_access_enabled is True
        assert member.device_access_grp == 1


class TestSetMemberAccessOnDevices:
    def test_queues_disable_command(self, db: Session):
        member, _plan = _seed_member_and_plan(db)
        db.add(
            PushDevice(
                serial_number="TBS2254700504",
                is_active=True,
            )
        )
        _seed_push_registration(db, member_id=member.id)
        db.commit()

        commands = PushDeviceService(db).set_member_access_on_devices(
            member.id,
            member.full_name,
            enabled=False,
        )
        assert len(commands) == 1
        assert f"Grp={settings.device_access_group_denied}" in commands[0].command
        assert "Pri=1" not in commands[0].command
        assert f"PIN={member.id}" in commands[0].command

    def test_queues_enable_command(self, db: Session):
        member, _plan = _seed_member_and_plan(db)
        db.add(PushDevice(serial_number="TBS2254700504", is_active=True))
        _seed_push_registration(db, member_id=member.id)
        db.commit()

        commands = PushDeviceService(db).set_member_access_on_devices(
            member.id,
            member.full_name,
            enabled=True,
        )
        assert len(commands) == 1
        assert f"Grp={settings.device_access_group_active}" in commands[0].command
        assert "Pri=0" in commands[0].command


class TestQueueMemberSyncInactiveGrp:
    def test_resync_expired_member_queues_grp2(self, db: Session):
        member, plan = _seed_member_and_plan(db)
        sub = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date.today() - timedelta(days=40),
            end_date=date.today() - timedelta(days=1),
            status="expired",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
        db.add_all([sub, PushDevice(serial_number="TBS2254700504", is_active=True)])
        db.commit()

        svc = PushDeviceService(db)
        queued = svc._queue_member_sync_commands(  # noqa: SLF001
            member=member,
            device_serial="TBS2254700504",
            salt_base=member.id,
            commit=True,
        )
        assert len(queued) >= 1
        assert f"Grp={settings.device_access_group_denied}" in queued[0].command
        assert "Pri=1" not in queued[0].command


class TestExpiredSubscriptionDeviceSync:
    def test_expiry_disables_when_no_other_active_plan(self, db: Session, monkeypatch):
        member, plan = _seed_member_and_plan(db)
        sub = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date.today() - timedelta(days=40),
            end_date=date.today() - timedelta(days=1),
            status="active",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
        db.add(sub)
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).sync_expired_subscriptions()

        db.refresh(sub)
        assert sub.status == "expired"
        mock_push.set_member_access_on_devices.assert_called_once_with(
            member.id,
            member.full_name,
            enabled=False,
        )

    def test_nightly_sync_marks_expired_and_disables_all_without_active_plan(
        self, db: Session, monkeypatch
    ):
        member, plan = _seed_member_and_plan(db)
        sub = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date.today() - timedelta(days=40),
            end_date=date.today() - timedelta(days=1),
            status="active",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
        db.add(sub)
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            result = SubscriptionService(db).run_nightly_expired_membership_sync()

        db.refresh(sub)
        assert sub.status == "expired"
        assert result["subscriptions_marked_expired"] == 1
        assert result["members_device_synced"] == 1
        assert result["members_disabled_on_device"] == 1
        mock_push.set_member_access_on_devices.assert_called_once_with(
            member.id,
            member.full_name,
            enabled=False,
        )

    def test_nightly_skips_members_already_marked_inactive_on_device(
        self, db: Session, monkeypatch
    ):
        member, plan = _seed_member_and_plan(db)
        member.device_access_enabled = False
        member.device_access_grp = settings.device_access_group_denied
        sub = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date.today() - timedelta(days=40),
            end_date=date.today() - timedelta(days=10),
            status="expired",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
        db.add(sub)
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            result = SubscriptionService(db).run_nightly_expired_membership_sync()

        assert result["subscriptions_marked_expired"] == 0
        assert result["members_device_synced"] == 0
        mock_push.set_member_access_on_devices.assert_not_called()

    def test_expiry_keeps_access_when_another_active_plan_exists(self, db: Session, monkeypatch):
        member, plan = _seed_member_and_plan(db)
        today = date.today()
        expired = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=today - timedelta(days=60),
            end_date=today - timedelta(days=1),
            status="active",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
        successor = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=today,
            end_date=today + timedelta(days=25),
            status="scheduled",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
            duration_value=25,
            duration_unit="days",
        )
        db.add_all([expired, successor])
        db.commit()
        db.refresh(expired)
        db.refresh(successor)
        successor.resume_after_subscription_id = expired.id
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).sync_expired_subscriptions()

        db.refresh(expired)
        db.refresh(successor)
        assert expired.status == "expired"
        assert successor.status == "active"
        mock_push.set_member_access_on_devices.assert_not_called()

    def test_member_has_active_membership_helper(self, db: Session):
        member, plan = _seed_member_and_plan(db)
        repo = SubscriptionRepository(db)
        assert repo.member_has_active_membership(member.id, date.today()) is False

        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=date.today(),
                end_date=date.today() + timedelta(days=10),
                status="active",
                payment_status="pending",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        db.commit()
        assert repo.member_has_active_membership(member.id, date.today()) is True
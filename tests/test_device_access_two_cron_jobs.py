"""Two-job device access: nightly Group 2 only, morning Group 1 recovery."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from models import DeviceCommand, Invoice, Member, MembershipPlan, MembershipSubscription, PushDevice
from models.device_command import CommandStatus
from repositories.subscription_repository import SubscriptionRepository
from routes.internal import cron_reactivate_device_access, cron_sync_expired_memberships
from services.subscription_service import SubscriptionService
from database import Base

_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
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
    Base.metadata.create_all(bind=engine, tables=_TABLES)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _seed_device(db: Session, serial: str = "TBS2254700504") -> PushDevice:
    device = PushDevice(serial_number=serial, is_active=True)
    db.add(device)
    db.commit()
    return device


def _seed_registration(
    db: Session,
    *,
    member_id: int,
    serial: str = "TBS2254700504",
    command_id: str = "1001",
) -> None:
    db.add(
        DeviceCommand(
            command_id=command_id,
            device_serial=serial,
            command=(
                f"C:{command_id}:DATA USER PIN={member_id}\tName=Member\tPri=0\tGroup=1"
            ),
            status=CommandStatus.COMPLETED,
            completed_at=datetime.now(timezone.utc),
        )
    )
    db.commit()


def _seed_member_plan(db: Session) -> tuple[Member, MembershipPlan]:
    member = Member(
        full_name="Cron Tester",
        mobile_number="9900001000",
        joined_at=date(2026, 1, 1),
        status="active",
        device_access_enabled=False,
        device_access_grp=settings.device_access_group_denied,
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


class TestNightlyDeactivationOnly:
    def test_nightly_never_queues_group_1(self, db: Session, monkeypatch):
        member, plan = _seed_member_plan(db)
        _seed_device(db)
        _seed_registration(db, member_id=member.id)
        today = date.today()
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=today,
                end_date=today + timedelta(days=10),
                status="active",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        db.commit()

        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: today,
        )
        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_nightly_expired_membership_sync()

        for call in mock_push.set_member_access_on_devices.call_args_list:
            enabled = call.kwargs.get("enabled")
            assert enabled is not True

    def test_nightly_queues_group_2_when_not_entitled(self, db: Session, monkeypatch):
        member, plan = _seed_member_plan(db)
        _seed_device(db)
        _seed_registration(db, member_id=member.id)
        today = date.today()
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=today - timedelta(days=40),
                end_date=today - timedelta(days=1),
                status="active",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        member.device_access_enabled = True
        member.device_access_grp = settings.device_access_group_active
        db.commit()

        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: today,
        )
        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_nightly_expired_membership_sync()

        mock_push.set_member_access_on_devices.assert_called()
        assert mock_push.set_member_access_on_devices.call_args.kwargs["enabled"] is False


class TestMorningReactivation:
    def test_finds_deactivated_entitled_members(self, db: Session):
        member, plan = _seed_member_plan(db)
        today = date.today()
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=today - timedelta(days=1),
                end_date=today + timedelta(days=10),
                status="active",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        db.commit()
        repo = SubscriptionRepository(db)
        assert member.id in repo.list_member_ids_deactivated_with_effective_membership(today)

    def test_skips_future_membership(self, db: Session):
        member, plan = _seed_member_plan(db)
        today = date(2026, 12, 23)
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=date(2026, 12, 24),
                end_date=date(2027, 1, 23),
                status="scheduled",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        db.commit()
        repo = SubscriptionRepository(db)
        assert repo.member_has_active_membership(member.id, today) is False
        assert member.id not in repo.list_member_ids_deactivated_with_effective_membership(today)

    def test_morning_queues_group_1_for_entitled(self, db: Session, monkeypatch):
        member, plan = _seed_member_plan(db)
        _seed_device(db)
        _seed_registration(db, member_id=member.id)
        today = date.today()
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=today - timedelta(days=1),
                end_date=today + timedelta(days=10),
                status="active",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        db.commit()

        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: today,
        )
        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_morning_device_access_reactivation()

        mock_push.set_member_access_on_devices.assert_called_once_with(
            member.id,
            member.full_name,
            enabled=True,
        )

    def test_morning_repeat_skips_when_already_enabled_flags(self, db: Session, monkeypatch):
        member, plan = _seed_member_plan(db)
        _seed_device(db)
        _seed_registration(db, member_id=member.id)
        today = date.today()
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=today - timedelta(days=1),
                end_date=today + timedelta(days=10),
                status="active",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        member.device_access_enabled = True
        member.device_access_grp = settings.device_access_group_active
        db.commit()

        monkeypatch.setattr(
            "services.subscription_service.membership_business_today",
            lambda **_: today,
        )
        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        mock_push = MagicMock()
        with patch("services.push_device_service.PushDeviceService", return_value=mock_push):
            SubscriptionService(db).run_morning_device_access_reactivation()

        mock_push.set_member_access_on_devices.assert_not_called()


class TestPerDeviceRegistration:
    def test_no_command_without_registration_on_serial(self, db: Session, monkeypatch):
        member, plan = _seed_member_plan(db)
        _seed_device(db, serial="SERIAL-A")
        _seed_device(db, serial="SERIAL-B")
        _seed_registration(db, member_id=member.id, serial="SERIAL-A", command_id="1")
        today = date.today()
        db.add(
            MembershipSubscription(
                member_id=member.id,
                plan_id=plan.id,
                start_date=today - timedelta(days=1),
                end_date=today + timedelta(days=10),
                status="active",
                payment_status="paid",
                base_price=1000,
                tax_percent=18,
                tax_amount=180,
                total_amount=1180,
            )
        )
        db.commit()

        monkeypatch.setattr("services.subscription_service.settings.device_push_enabled", True)
        from services.push_device_service import PushDeviceService

        cmds = PushDeviceService(db).set_member_access_on_devices(
            member.id,
            member.full_name,
            enabled=True,
        )
        assert len(cmds) == 1
        assert cmds[0].device_serial == "SERIAL-A"

    def test_skips_grp_when_pending_data_user(self, db: Session):
        member, _ = _seed_member_plan(db)
        serial = "SERIAL-A"
        _seed_device(db, serial=serial)
        db.add(
            DeviceCommand(
                command_id="pending-user",
                device_serial=serial,
                command=f"C:9:DATA USER PIN={member.id}\tName=x\tPri=0\tGroup=1",
                status=CommandStatus.PENDING,
            )
        )
        db.commit()

        from services.push_device_service import PushDeviceService

        cmds = PushDeviceService(db).set_member_access_on_devices(
            member.id,
            member.full_name,
            enabled=False,
        )
        assert cmds == []


class TestCronEndpoints:
    def test_morning_endpoint_requires_secret(self, db: Session, monkeypatch):
        from fastapi import HTTPException

        monkeypatch.setattr("routes.internal.settings.cron_secret", "")
        with pytest.raises(HTTPException) as exc:
            cron_reactivate_device_access(db=db, x_cron_secret="x")
        assert exc.value.status_code == 503

        monkeypatch.setattr("routes.internal.settings.cron_secret", "secret")
        with pytest.raises(HTTPException) as exc:
            cron_reactivate_device_access(db=db, x_cron_secret="wrong")
        assert exc.value.status_code == 401

        resp = cron_reactivate_device_access(db=db, x_cron_secret="secret")
        assert resp.members_candidates == 0

        cron_sync_expired_memberships(db=db, x_cron_secret="secret")
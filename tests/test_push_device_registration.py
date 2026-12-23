"""Tests for per-device PUSH registration evidence."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.push_device_registration import (
    has_equivalent_grp_command_in_flight,
    has_pending_user_registration_on_device,
    is_member_registered_on_device,
)
from database import Base
from models import DeviceCommand
from models.device_command import CommandStatus

_TABLES = [DeviceCommand.__table__]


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


class TestRegistrationEvidence:
    def test_completed_data_user_counts_as_registered(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="1",
                device_serial="DEV1",
                command="C:1:DATA USER PIN=42\tName=x\tPri=0\tGroup=1",
                status=CommandStatus.COMPLETED,
                completed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()
        assert is_member_registered_on_device(db, member_pin=42, device_serial="DEV1") is True

    def test_userinfo_only_does_not_count(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="2",
                device_serial="DEV1",
                command="C:2:DATA UPDATE USERINFO PIN=42\tName=x\tPri=0\tGrp=1",
                status=CommandStatus.COMPLETED,
                completed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()
        assert is_member_registered_on_device(db, member_pin=42, device_serial="DEV1") is False

    def test_delete_revokes_registration(self, db: Session):
        from datetime import timedelta

        reg_time = datetime.now(timezone.utc)
        delete_time = reg_time + timedelta(seconds=1)
        db.add_all(
            [
                DeviceCommand(
                    command_id="3",
                    device_serial="DEV1",
                    command="C:3:DATA USER PIN=42\tName=x\tPri=0\tGroup=1",
                    status=CommandStatus.COMPLETED,
                    completed_at=reg_time,
                ),
                DeviceCommand(
                    command_id="4",
                    device_serial="DEV1",
                    command="C:4:DATA DELETE USERINFO PIN=42",
                    status=CommandStatus.COMPLETED,
                    completed_at=delete_time,
                ),
            ]
        )
        db.commit()
        assert is_member_registered_on_device(db, member_pin=42, device_serial="DEV1") is False

    def test_pending_user_blocks_grp_duplicate(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="5",
                device_serial="DEV1",
                command="C:5:DATA USER PIN=7\tName=x\tPri=0\tGroup=1",
                status=CommandStatus.PENDING,
            )
        )
        db.commit()
        assert has_pending_user_registration_on_device(db, member_pin=7, device_serial="DEV1") is True

    def test_in_flight_grp_dedup(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="6",
                device_serial="DEV1",
                command="C:6:DATA UPDATE USERINFO PIN=8\tName=x\tPri=0\tGrp=2",
                status=CommandStatus.EXECUTING,
            )
        )
        db.commit()
        assert (
            has_equivalent_grp_command_in_flight(
                db, member_pin=8, device_serial="DEV1", access_grp=2
            )
            is True
        )


class TestExactPinTokenMatching:
    """PIN=42 must not match commands for PIN=420 (prefix collision)."""

    def test_registration_pin_prefix_collision(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="10",
                device_serial="DEV1",
                command="C:10:DATA USER PIN=420\tName=x\tPri=0\tGroup=1",
                status=CommandStatus.COMPLETED,
                completed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()
        assert is_member_registered_on_device(db, member_pin=42, device_serial="DEV1") is False
        assert is_member_registered_on_device(db, member_pin=420, device_serial="DEV1") is True

    def test_pending_user_pin_prefix_collision(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="11",
                device_serial="DEV1",
                command="C:11:DATA USER PIN=420\tName=x\tPri=0\tGroup=1",
                status=CommandStatus.PENDING,
            )
        )
        db.commit()
        assert has_pending_user_registration_on_device(db, member_pin=42, device_serial="DEV1") is False
        assert has_pending_user_registration_on_device(db, member_pin=420, device_serial="DEV1") is True

    def test_in_flight_grp_pin_prefix_collision(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="12",
                device_serial="DEV1",
                command="C:12:DATA UPDATE USERINFO PIN=420\tName=x\tPri=0\tGrp=2",
                status=CommandStatus.EXECUTING,
            )
        )
        db.commit()
        assert (
            has_equivalent_grp_command_in_flight(
                db, member_pin=42, device_serial="DEV1", access_grp=2
            )
            is False
        )
        assert (
            has_equivalent_grp_command_in_flight(
                db, member_pin=420, device_serial="DEV1", access_grp=2
            )
            is True
        )

    def test_short_pin_not_matched_by_longer_pin_command(self, db: Session):
        db.add(
            DeviceCommand(
                command_id="13",
                device_serial="DEV1",
                command="C:13:DATA USER PIN=42\tName=x\tPri=0\tGroup=1",
                status=CommandStatus.COMPLETED,
                completed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()
        assert is_member_registered_on_device(db, member_pin=420, device_serial="DEV1") is False
"""GMS integration request nonces (replay protection)."""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "q2r3s4t5u6v7"
down_revision: Union[str, Sequence[str], None] = "p1q2r3s4t5u6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "gms_integration_request_nonces",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("nonce", sa.String(length=128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_gms_integration_request_nonces_nonce",
        "gms_integration_request_nonces",
        ["nonce"],
        unique=True,
    )
    op.create_index(
        "ix_gms_integration_request_nonces_expires_at",
        "gms_integration_request_nonces",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_gms_integration_request_nonces_expires_at", table_name="gms_integration_request_nonces")
    op.drop_index("uq_gms_integration_request_nonces_nonce", table_name="gms_integration_request_nonces")
    op.drop_table("gms_integration_request_nonces")
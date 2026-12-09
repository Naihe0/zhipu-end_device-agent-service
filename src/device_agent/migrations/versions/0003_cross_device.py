"""跨设备关联：多设备事件、设备关联证据、调查任务标记

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DT = sa.DateTime(timezone=True)


def upgrade() -> None:
    with op.batch_alter_table("intent_logs") as batch:
        batch.add_column(sa.Column("investigate", sa.Boolean(), nullable=False, server_default=sa.false()))

    op.create_table(
        "incident_devices",
        sa.Column("incident_id", sa.String(100), primary_key=True),
        sa.Column("device_id", sa.String(100), primary_key=True),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("added_at", DT, nullable=False),
    )
    op.create_index("ix_incident_devices_device_id", "incident_devices", ["device_id"])
    # 已有事件：触发它的设备即其成员
    op.execute(
        "INSERT INTO incident_devices (incident_id, device_id, role, reason, added_at) "
        "SELECT incident_id, device_id, 'origin', '', opened_at FROM incidents"
    )

    op.create_table(
        "device_link_observations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("incident_id", sa.String(100), nullable=False),
        sa.Column("source_device_id", sa.String(100), nullable=False),
        sa.Column("target_device_id", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("created_at", DT, nullable=False),
        sa.UniqueConstraint(
            "incident_id", "source_device_id", "target_device_id", "kind", name="uq_device_link_observation"
        ),
    )
    op.create_index(
        "ix_device_link_observations_source_device_id", "device_link_observations", ["source_device_id"]
    )
    op.create_index("ix_device_link_observations_created_at", "device_link_observations", ["created_at"])


def downgrade() -> None:
    op.drop_table("device_link_observations")
    op.drop_table("incident_devices")
    with op.batch_alter_table("intent_logs") as batch:
        batch.drop_column("investigate")

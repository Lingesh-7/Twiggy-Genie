"""stage4 reconfirm guardrails

Adds two-step confirmation tracking for orders above Rs2000:
- reconfirm_ack: True only on a fresh preview issued after the first
  confirmation was refused with RECONFIRM_REQUIRED for the same cart hash.
- reconfirm_refused_at: set when place_order refuses a first confirmation.

Revision ID: b7c1d2e3f4a5
Revises: 885b76968900
Create Date: 2026-12-26 11:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7c1d2e3f4a5'
down_revision: Union[str, Sequence[str], None] = '885b76968900'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('confirmations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('reconfirm_ack', sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column('reconfirm_refused_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('confirmations', schema=None) as batch_op:
        batch_op.drop_column('reconfirm_refused_at')
        batch_op.drop_column('reconfirm_ack')

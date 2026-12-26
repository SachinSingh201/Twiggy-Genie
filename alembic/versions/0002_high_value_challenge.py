"""Add high_value_challenged_at to order_confirmations.

Revision ID: 0002_high_value_challenge
Revises: 0001_initial_schema
Create Date: 2026-12-26
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0002_high_value_challenge"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "order_confirmations",
        sa.Column("high_value_challenged_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("order_confirmations", "high_value_challenged_at")

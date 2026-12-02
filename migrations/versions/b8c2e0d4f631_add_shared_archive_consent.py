"""Require opt-in consent before copying audio to the shared archive.

Revision ID: b8c2e0d4f631
Revises: f17a9b2c4d6e
Create Date: 2026-11-25 02:30:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8c2e0d4f631"
down_revision: Union[str, Sequence[str], None] = "f17a9b2c4d6e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user_preferences",
        sa.Column(
            "shared_archive_consent",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("user_preferences", "shared_archive_consent")

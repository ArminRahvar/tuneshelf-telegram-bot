"""Preserve pending submissions, interaction state, and archive mappings.

Revision ID: d9e64c0a3b71
Revises: a7c3e2f1d4b6
Create Date: 2026-11-25 00:17:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9e64c0a3b71"
down_revision: Union[str, Sequence[str], None] = "a7c3e2f1d4b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


ID_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "pending_track_submissions",
        sa.Column("user_id", ID_TYPE, nullable=False),
        sa.Column("source_chat_id", ID_TYPE, nullable=False),
        sa.Column("source_message_id", ID_TYPE, nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("performer", sa.Text(), nullable=True),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("file_unique_id", sa.Text(), nullable=True),
        sa.Column("release_title", sa.Text(), nullable=True),
        sa.Column("musicbrainz_recording_id", sa.Text(), nullable=True),
        sa.Column("telegram_file_id", sa.Text(), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("mime_type", sa.Text(), nullable=True),
        sa.Column("original_filename", sa.Text(), nullable=True),
        sa.Column("release_year", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "source_message_id > 0",
            name="ck_pending_track_source_message_id",
        ),
        sa.CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_pending_track_duration",
        ),
        sa.CheckConstraint(
            "release_year IS NULL OR release_year BETWEEN 1000 AND 9999",
            name="ck_pending_track_release_year",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.telegram_user_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "user_id",
            "source_chat_id",
            "source_message_id",
        ),
    )
    op.create_table(
        "user_interaction_states",
        sa.Column("user_id", ID_TYPE, nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.telegram_user_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id"),
    )

    with op.batch_alter_table("legacy_import_maps") as batch_op:
        batch_op.drop_constraint("ck_legacy_import_map_entity_type", type_="check")
        batch_op.create_check_constraint(
            "ck_legacy_import_map_entity_type",
            "entity_type IN ('playlist', 'track', 'metadata_track', 'tag', "
            "'archive_asset')",
        )


def downgrade() -> None:
    connection = op.get_bind()
    pending_count = connection.execute(
        sa.text("SELECT COUNT(*) FROM pending_track_submissions")
    ).scalar_one()
    state_count = connection.execute(
        sa.text("SELECT COUNT(*) FROM user_interaction_states")
    ).scalar_one()
    archive_map_count = connection.execute(
        sa.text(
            "SELECT COUNT(*) FROM legacy_import_maps "
            "WHERE entity_type = 'archive_asset'"
        )
    ).scalar_one()
    if pending_count or state_count or archive_map_count:
        raise RuntimeError(
            "Cannot downgrade while pending submissions, user states, or archive "
            "mappings exist."
        )

    with op.batch_alter_table("legacy_import_maps") as batch_op:
        batch_op.drop_constraint("ck_legacy_import_map_entity_type", type_="check")
        batch_op.create_check_constraint(
            "ck_legacy_import_map_entity_type",
            "entity_type IN ('playlist', 'track', 'metadata_track', 'tag')",
        )
    op.drop_table("user_interaction_states")
    op.drop_table("pending_track_submissions")

"""Add source identity, delivery attempts, and recoverable download leases.

Revision ID: f7d91a2c6e40
Revises: b8c2e0d4f631
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.database.source_identity import provider_asset_identity, source_hash


revision: str = "f7d91a2c6e40"
down_revision: Union[str, Sequence[str], None] = "b8c2e0d4f631"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


BLOCKING_STATUSES = (
    "pending",
    "processing",
    "converting",
    "uploading",
    "delivery_unknown",
)


def _preflight_source_hashes(connection: sa.Connection) -> None:
    rows = connection.execute(
        sa.text(
            "SELECT id, user_id, source_url, status "
            "FROM download_jobs ORDER BY id"
        )
    ).mappings()
    seen: dict[tuple[int, str], list[int]] = {}
    invalid_job_ids: list[int] = []
    for row in rows:
        try:
            computed_hash = source_hash(str(row["source_url"]))
        except ValueError:
            invalid_job_ids.append(int(row["id"]))
            continue
        if row["status"] in BLOCKING_STATUSES:
            seen.setdefault((int(row["user_id"]), computed_hash), []).append(
                int(row["id"])
            )
    if invalid_job_ids:
        identifiers = ",".join(str(job_id) for job_id in invalid_job_ids)
        raise RuntimeError(
            "Download source migration stopped: invalid legacy source URLs "
            f"(job IDs only: {identifiers}). Repair them explicitly; no jobs were modified."
        )
    conflicts = [tuple(ids) for ids in seen.values() if len(ids) > 1]
    if conflicts:
        identifiers = "; ".join(
            ",".join(str(job_id) for job_id in group) for group in conflicts
        )
        raise RuntimeError(
            "Download source migration stopped: active jobs collide after "
            f"canonicalization (job IDs only: {identifiers}). Resolve explicitly "
            "and rerun the migration; no jobs were modified."
        )


def upgrade() -> None:
    connection = op.get_bind()
    _preflight_source_hashes(connection)

    op.add_column(
        "download_jobs",
        sa.Column("source_hash", sa.String(length=64), nullable=True),
    )
    rows = connection.execute(
        sa.text("SELECT id, source_url FROM download_jobs ORDER BY id")
    ).mappings()
    for row in rows:
        connection.execute(
            sa.text("UPDATE download_jobs SET source_hash = :source_hash WHERE id = :id"),
            {
                "id": int(row["id"]),
                "source_hash": source_hash(str(row["source_url"])),
            },
        )

    with op.batch_alter_table("download_jobs") as batch_op:
        batch_op.alter_column("source_hash", existing_type=sa.String(64), nullable=False)
        batch_op.drop_constraint("ck_download_jobs_status", type_="check")
        batch_op.create_check_constraint(
            "ck_download_jobs_status",
            "status IN ('pending', 'processing', 'converting', 'uploading', "
            "'delivery_unknown', 'completed', 'failed', 'cancelled')",
        )
        batch_op.add_column(
            sa.Column(
                "retry_of_job_id",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                nullable=True,
            )
        )
        batch_op.add_column(sa.Column("lease_owner", sa.String(128), nullable=True))
        batch_op.add_column(
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(sa.Column("resolution", sa.String(32), nullable=True))
        batch_op.add_column(
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_download_jobs_retry_of",
            "download_jobs",
            ["retry_of_job_id"],
            ["id"],
            ondelete="SET NULL",
        )

    connection.execute(
        sa.text(
            "UPDATE download_jobs SET status = 'delivery_unknown' "
            "WHERE status = 'uploading'"
        )
    )
    op.create_index(
        "uq_download_jobs_active_source",
        "download_jobs",
        ["user_id", "source_hash"],
        unique=True,
        sqlite_where=sa.text(
            "status IN ('pending', 'processing', 'converting', "
            "'uploading', 'delivery_unknown')"
        ),
        postgresql_where=sa.text(
            "status IN ('pending', 'processing', 'converting', "
            "'uploading', 'delivery_unknown')"
        ),
    )

    id_type = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "track_sources",
        sa.Column("id", id_type, autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("canonical_identifier", sa.String(length=255), nullable=False),
        sa.Column("track_id", id_type, nullable=True),
        sa.Column(
            "mapping_status",
            sa.String(length=16),
            server_default="unmapped",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "mapping_status IN ('unmapped', 'confirmed', 'conflict')",
            name="ck_track_source_mapping_status",
        ),
        sa.CheckConstraint(
            "length(trim(provider)) > 0 AND length(trim(resource_type)) > 0 "
            "AND length(trim(canonical_identifier)) > 0",
            name="ck_track_source_identity_nonempty",
        ),
        sa.ForeignKeyConstraint(
            ["track_id"], ["catalog_tracks.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "resource_type",
            "canonical_identifier",
            name="uq_track_source_identity",
        ),
    )
    op.create_index("ix_track_sources_track", "track_sources", ["track_id"])
    source_rows = connection.execute(
        sa.text(
            "SELECT id, source_provider, source_identifier FROM catalog_tracks "
            "WHERE source_provider IN ('youtube', 'youtube_music') "
            "AND source_identifier IS NOT NULL"
        )
    ).mappings()
    mapped_tracks: dict[tuple[str, str, str], set[int]] = {}
    for row in source_rows:
        identity = provider_asset_identity(str(row["source_identifier"]))
        if identity is not None:
            mapped_tracks.setdefault(identity, set()).add(int(row["id"]))
    for (provider, resource_type, identifier), track_ids in mapped_tracks.items():
        confirmed_track_id = next(iter(track_ids)) if len(track_ids) == 1 else None
        connection.execute(
            sa.text(
                "INSERT INTO track_sources (provider, resource_type, "
                "canonical_identifier, track_id, mapping_status) "
                "VALUES (:provider, :resource_type, :identifier, :track_id, :status)"
            ),
            {
                "provider": provider,
                "resource_type": resource_type,
                "identifier": identifier,
                "track_id": confirmed_track_id,
                "status": "confirmed" if confirmed_track_id is not None else "conflict",
            },
        )
    op.create_table(
        "download_delivery_attempts",
        sa.Column("id", id_type, autoincrement=True, nullable=False),
        sa.Column("job_id", id_type, nullable=False),
        sa.Column("user_id", id_type, nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("recipient_chat_id", id_type, nullable=False),
        sa.Column("telegram_message_id", id_type, nullable=True),
        sa.Column("telegram_file_id", sa.Text(), nullable=True),
        sa.Column("telegram_file_unique_id", sa.Text(), nullable=True),
        sa.Column("mime_type", sa.String(length=255), nullable=True),
        sa.Column("original_filename", sa.Text(), nullable=True),
        sa.Column("attempt_status", sa.String(length=24), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("error_classification", sa.String(length=64), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "attempt_number > 0", name="ck_delivery_attempt_number"
        ),
        sa.CheckConstraint(
            "attempt_status IN ('sending', 'receipt_persisted', 'rejected', "
            "'unknown', 'user_confirmed', 'resend_authorized', 'registered')",
            name="ck_delivery_attempt_status",
        ),
        sa.CheckConstraint(
            "outcome IN ('unknown', 'confirmed', 'rejected')",
            name="ck_delivery_attempt_outcome",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["download_jobs.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.telegram_user_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "job_id", "attempt_number", name="uq_delivery_attempt_number"
        ),
        sa.UniqueConstraint(
            "recipient_chat_id",
            "telegram_message_id",
            name="uq_delivery_chat_message",
        ),
    )


def downgrade() -> None:
    raise RuntimeError(
        "This migration is intentionally irreversible to protect delivery receipts, "
        "retry history, and source identity. Preserve a database backup and use a "
        "forward repair migration instead of dropping these records."
    )

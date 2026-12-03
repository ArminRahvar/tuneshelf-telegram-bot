"""Add a canonical registry for recording-level catalog identities.

Revision ID: c4d2e8a17b60
Revises: f7d91a2c6e40
"""

from collections import defaultdict
from typing import Sequence, Union
import warnings

from alembic import op
import sqlalchemy as sa

from app.database.source_identity import (
    normalize_isrc,
    normalize_musicbrainz_recording_id,
)


revision: str = "c4d2e8a17b60"
down_revision: Union[str, Sequence[str], None] = "f7d91a2c6e40"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    id_type = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "catalog_track_identifiers",
        sa.Column("id", id_type, autoincrement=True, nullable=False),
        sa.Column("namespace", sa.String(length=32), nullable=False),
        sa.Column("normalized_value", sa.String(length=64), nullable=False),
        sa.Column("track_id", id_type, nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "namespace IN ('isrc', 'musicbrainz_recording')",
            name="ck_catalog_track_identifier_namespace",
        ),
        sa.CheckConstraint(
            "status IN ('confirmed', 'conflict')",
            name="ck_catalog_track_identifier_status",
        ),
        sa.CheckConstraint(
            "(status = 'confirmed' AND track_id IS NOT NULL) OR "
            "(status = 'conflict' AND track_id IS NULL)",
            name="ck_catalog_track_identifier_mapping",
        ),
        sa.CheckConstraint(
            "length(trim(normalized_value)) > 0",
            name="ck_catalog_track_identifier_value",
        ),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["catalog_tracks.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "namespace",
            "normalized_value",
            name="uq_catalog_track_identifier",
        ),
    )
    op.create_index(
        "ix_catalog_track_identifiers_track",
        "catalog_track_identifiers",
        ["track_id"],
    )

    rows = op.get_bind().execute(
        sa.text(
            "SELECT id, isrc, musicbrainz_recording_id "
            "FROM catalog_tracks ORDER BY id"
        )
    ).mappings()
    grouped: defaultdict[tuple[str, str], set[int]] = defaultdict(set)
    invalid_counts: defaultdict[str, int] = defaultdict(int)
    for row in rows:
        track_id = int(row["id"])
        isrc = normalize_isrc(row["isrc"])
        mbid = normalize_musicbrainz_recording_id(
            row["musicbrainz_recording_id"]
        )
        if row["isrc"] is not None:
            if isrc is None:
                invalid_counts["isrc"] += 1
            else:
                grouped[("isrc", isrc)].add(track_id)
        if row["musicbrainz_recording_id"] is not None:
            if mbid is None:
                invalid_counts["musicbrainz_recording"] += 1
            else:
                grouped[("musicbrainz_recording", mbid)].add(track_id)

    collision_counts: defaultdict[str, int] = defaultdict(int)
    for (namespace, value), track_ids in grouped.items():
        track_id = next(iter(track_ids)) if len(track_ids) == 1 else None
        status = "confirmed" if track_id is not None else "conflict"
        collision_counts[namespace] += int(status == "conflict")
        op.get_bind().execute(
            sa.text(
                "INSERT INTO catalog_track_identifiers "
                "(namespace, normalized_value, track_id, status) "
                "VALUES (:namespace, :value, :track_id, :status)"
            ),
            {
                "namespace": namespace,
                "value": value,
                "track_id": track_id,
                "status": status,
            },
        )

    collisions = sum(collision_counts.values())
    invalid = sum(invalid_counts.values())
    if collisions or invalid:
        warnings.warn(
            "Catalog identity backfill preserved "
            f"{collisions} conflicting identifiers and skipped {invalid} invalid "
            "legacy values; no catalog tracks were merged or modified.",
            RuntimeWarning,
            stacklevel=2,
        )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade from the recording identity registry is intentionally irreversible."
    )

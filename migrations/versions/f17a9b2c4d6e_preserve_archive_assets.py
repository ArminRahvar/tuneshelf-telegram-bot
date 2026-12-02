"""Preserve shared archive assets when a catalog track is removed.

Revision ID: f17a9b2c4d6e
Revises: e64b15d13f20
Create Date: 2026-11-25 01:45:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f17a9b2c4d6e"
down_revision: Union[str, Sequence[str], None] = "e64b15d13f20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CONSTRAINT_NAME = "fk_archive_assets_track_id_catalog_tracks"
NAMING_CONVENTION = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"
}


def _archive_track_foreign_key_name() -> str:
    foreign_keys = sa.inspect(op.get_bind()).get_foreign_keys("archive_assets")
    for foreign_key in foreign_keys:
        if (
            foreign_key["constrained_columns"] == ["track_id"]
            and foreign_key["referred_table"] == "catalog_tracks"
        ):
            return foreign_key["name"] or CONSTRAINT_NAME
    raise RuntimeError(
        "Expected archive_assets.track_id foreign key was not found."
    )


def upgrade() -> None:
    constraint_name = _archive_track_foreign_key_name()
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(
            "archive_assets",
            naming_convention=NAMING_CONVENTION,
        ) as batch_op:
            batch_op.drop_constraint(constraint_name, type_="foreignkey")
            batch_op.create_foreign_key(
                CONSTRAINT_NAME,
                "catalog_tracks",
                ["track_id"],
                ["id"],
                ondelete="SET NULL",
            )
        return

    op.drop_constraint(
        constraint_name,
        "archive_assets",
        type_="foreignkey",
    )
    op.create_foreign_key(
        CONSTRAINT_NAME,
        "archive_assets",
        "catalog_tracks",
        ["track_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    constraint_name = _archive_track_foreign_key_name()
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(
            "archive_assets",
            naming_convention=NAMING_CONVENTION,
        ) as batch_op:
            batch_op.drop_constraint(constraint_name, type_="foreignkey")
            batch_op.create_foreign_key(
                CONSTRAINT_NAME,
                "catalog_tracks",
                ["track_id"],
                ["id"],
                ondelete="CASCADE",
            )
        return

    op.drop_constraint(
        constraint_name,
        "archive_assets",
        type_="foreignkey",
    )
    op.create_foreign_key(
        CONSTRAINT_NAME,
        "archive_assets",
        "catalog_tracks",
        ["track_id"],
        ["id"],
        ondelete="CASCADE",
    )

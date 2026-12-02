"""Move PostgreSQL runtime state into Alembic-managed tables.

Revision ID: e64b15d13f20
Revises: d9e64c0a3b71
Create Date: 2026-11-25 01:10:00.000000
"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


revision: str = "e64b15d13f20"
down_revision: Union[str, Sequence[str], None] = "d9e64c0a3b71"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


STATE_TABLES = (
    (
        "pending_tracks",
        "pending_track_submissions",
        ("user_id", "source_chat_id", "source_message_id"),
        {
            "user_id",
            "source_chat_id",
            "source_message_id",
            "title",
            "media_type",
        },
    ),
    (
        "user_states",
        "user_interaction_states",
        ("user_id",),
        {"user_id", "action"},
    ),
)


def _prepare_legacy_rows(
    connection: sa.Connection,
    source_name: str,
    target_name: str,
    primary_key: tuple[str, ...],
    required_columns: set[str],
) -> tuple[sa.Table | None, list[dict[str, object]]]:
    inspector = sa.inspect(connection)
    if not inspector.has_table(source_name):
        return None, []

    metadata = sa.MetaData()
    source = sa.Table(source_name, metadata, autoload_with=connection)
    target = sa.Table(target_name, metadata, autoload_with=connection)
    source_columns = set(source.c.keys())
    missing_columns = required_columns - source_columns
    if missing_columns:
        raise RuntimeError(
            f"Cannot migrate {source_name}: required columns are missing."
        )

    unsupported_columns = source_columns - set(target.c.keys())
    if unsupported_columns:
        raise RuntimeError(
            f"Cannot migrate {source_name}: it contains unsupported columns."
        )

    rows = connection.execute(sa.select(source)).mappings()
    inserts: list[dict[str, object]] = []
    for source_row in rows:
        values = {
            name: source_row[name]
            for name in source_columns
            if name in target.c
        }
        key_conditions = [
            target.c[name] == source_row[name]
            for name in primary_key
        ]
        existing = connection.execute(
            sa.select(target).where(sa.and_(*key_conditions))
        ).mappings().one_or_none()
        if existing is not None:
            if any(existing[name] != value for name, value in values.items()):
                raise RuntimeError(
                    f"Cannot migrate {source_name}: a target row conflicts."
                )
            continue
        inserts.append(values)
    return target, inserts


def upgrade() -> None:
    if context.is_offline_mode():
        return

    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if not inspector.has_table("users"):
        raise RuntimeError(
            "Cannot migrate interaction state before the users table exists."
        )

    prepared_rows: list[tuple[sa.Table, list[dict[str, object]]]] = []
    user_ids: set[int] = set()
    for source_name, _, _, required_columns in STATE_TABLES:
        if not inspector.has_table(source_name):
            continue
        source = sa.Table(
            source_name,
            sa.MetaData(),
            autoload_with=connection,
        )
        if required_columns - set(source.c.keys()):
            raise RuntimeError(
                f"Cannot migrate {source_name}: required columns are missing."
            )
        user_ids.update(
            int(user_id)
            for user_id in connection.execute(
                sa.select(source.c.user_id)
            ).scalars()
        )

    for source_name, target_name, primary_key, required_columns in STATE_TABLES:
        target, rows = _prepare_legacy_rows(
            connection,
            source_name,
            target_name,
            primary_key,
            required_columns,
        )
        if target is not None:
            prepared_rows.append((target, rows))

    users = sa.Table("users", sa.MetaData(), autoload_with=connection)
    for user_id in user_ids:
        values = {"telegram_user_id": user_id}
        if connection.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert

            statement = insert(users).values(**values).on_conflict_do_nothing()
        elif connection.dialect.name == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            statement = insert(users).values(**values).on_conflict_do_nothing()
        else:
            raise RuntimeError(
                "Interaction-state migration supports PostgreSQL and SQLite only."
            )
        connection.execute(statement)

    for target, rows in prepared_rows:
        for values in rows:
            connection.execute(target.insert().values(**values))


def downgrade() -> None:
    connection = op.get_bind()
    for table_name in ("pending_track_submissions", "user_interaction_states"):
        if not sa.inspect(connection).has_table(table_name):
            continue
        count = connection.execute(
            sa.text(f'SELECT COUNT(*) FROM "{table_name}"')
        ).scalar_one()
        if count:
            raise RuntimeError(
                "Cannot downgrade while pending submissions or interaction "
                "states exist."
            )

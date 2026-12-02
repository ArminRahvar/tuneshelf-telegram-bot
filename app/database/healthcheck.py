"""Database readiness check that never emits connection details."""

import argparse
import json
import os
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from app.database.engine import create_database_engine


ALEMBIC_CONFIG_PATH = Path(__file__).resolve().parents[2] / "alembic.ini"


def check_database(database_url: str) -> dict[str, Any]:
    engine = create_database_engine(database_url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1")).scalar_one()
            current_revision = MigrationContext.configure(
                connection
            ).get_current_revision()
            expected_revision = ScriptDirectory.from_config(
                Config(str(ALEMBIC_CONFIG_PATH))
            ).get_current_head()
            return {
                "status": (
                    "ready"
                    if current_revision == expected_revision
                    else "not_ready"
                ),
                "backend": connection.dialect.name,
                "alembic_revision": current_revision,
                "expected_revision": expected_revision,
            }
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check database connectivity and Alembic readiness."
    )
    parser.parse_args()
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("Set DATABASE_URL to the database to check.")
    try:
        report = check_database(database_url)
    except Exception as error:
        report = {
            "status": "unavailable",
            "exception_type": type(error).__name__,
        }
        print(json.dumps(report, sort_keys=True))
        raise SystemExit(1) from None
    print(json.dumps(report, sort_keys=True))
    if report["status"] != "ready":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

import logging
from typing import Any

from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url


LOGGER = logging.getLogger("playlist_bot.database")


def normalize_database_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    return url


def create_database_engine(url: str, **options: Any) -> Engine:
    normalized_url = normalize_database_url(url)
    options.setdefault("hide_parameters", True)
    if make_url(normalized_url).get_backend_name() in {"postgres", "postgresql"}:
        options.setdefault("pool_pre_ping", True)
    engine = sqlalchemy_create_engine(normalized_url, **options)
    event.listen(engine, "handle_error", _log_database_failure)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def _log_database_failure(exception_context: Any) -> None:
    LOGGER.error(
        "Database operation failed",
        extra={
            "event": "database.operation_failed",
            "database_backend": exception_context.engine.dialect.name,
            "exception_type": type(
                exception_context.original_exception
            ).__name__,
        },
    )


def _enable_sqlite_foreign_keys(connection: Any, _record: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()

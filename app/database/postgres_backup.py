"""Create protected PostgreSQL backups and apply a bounded retention policy."""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid
from typing import Any

from sqlalchemy.engine.url import make_url


DEFAULT_BACKUP_DIRECTORY = (
    Path.home() / ".local" / "state" / "tuneshelf" / "postgres-backups"
)
BACKUP_PATTERN = re.compile(
    r"^tuneshelf-postgres-\d{8}T\d{6}Z-[0-9a-f]{12}\.dump$"
)


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise PermissionError(
            "The backup directory must be owned by the current user "
            "and inaccessible to group/other."
        )


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _libpq_arguments(
    url: str,
    credential_directory: Path,
) -> tuple[list[str], dict[str, str], Path | None]:
    parsed = make_url(url)
    if parsed.get_backend_name() not in {"postgres", "postgresql"}:
        raise ValueError("DATABASE_URL must use PostgreSQL.")
    if not parsed.database:
        raise ValueError("DATABASE_URL must include a database name.")
    arguments: list[str] = []
    for option, value in (
        ("--host", parsed.host),
        ("--port", parsed.port),
        ("--username", parsed.username),
    ):
        if value is not None:
            arguments.extend((option, str(value)))
    arguments.extend(("--dbname", parsed.database))
    environment = os.environ.copy()
    environment.pop("PGPASSWORD", None)
    passfile: Path | None = None
    if parsed.password is not None:
        descriptor, name = tempfile.mkstemp(
            prefix=".pgpass-",
            dir=credential_directory,
            text=True,
        )
        passfile = Path(name)
        try:
            os.fchmod(descriptor, 0o600)
            host = parsed.host or "*"
            port = str(parsed.port) if parsed.port is not None else "*"
            username = parsed.username or "*"
            line = ":".join(
                _pgpass_escape(value)
                for value in (
                    host,
                    port,
                    parsed.database,
                    username,
                    parsed.password,
                )
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(line + "\n")
                file.flush()
                os.fsync(file.fileno())
        except Exception:
            passfile.unlink(missing_ok=True)
            raise
        environment["PGPASSFILE"] = str(passfile)
    return arguments, environment, passfile


def _verify_dump(path: Path, environment: dict[str, str]) -> None:
    try:
        result = subprocess.run(
            ["pg_restore", "--list", str(path)],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
    except FileNotFoundError:
        raise RuntimeError("pg_restore is required to verify PostgreSQL backups.") from None
    if result.returncode != 0:
        raise RuntimeError("pg_restore could not read the generated backup.")
    if not result.stdout.startswith(";"):
        raise RuntimeError("pg_restore returned an invalid archive listing.")


def _prune_old_backups(directory: Path, retention_days: int) -> list[str]:
    if retention_days < 1:
        raise ValueError("Retention days must be at least one.")
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    removed: list[str] = []
    for candidate in directory.iterdir():
        if not BACKUP_PATTERN.fullmatch(candidate.name) or not candidate.is_file():
            continue
        modified = datetime.fromtimestamp(
            candidate.stat().st_mtime,
            timezone.utc,
        )
        if modified >= cutoff:
            continue
        candidate.unlink()
        removed.append(candidate.name)
    return removed


def create_postgres_backup(
    database_url: str,
    output_directory: str | Path = DEFAULT_BACKUP_DIRECTORY,
    *,
    retention_days: int = 30,
) -> dict[str, Any]:
    if retention_days < 1:
        raise ValueError("Retention days must be at least one.")
    directory = Path(output_directory).expanduser().resolve()
    _ensure_private_directory(directory)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = directory / (
        f"tuneshelf-postgres-{timestamp}-{uuid.uuid4().hex[:12]}.dump"
    )
    partial_path = backup_path.with_suffix(backup_path.suffix + ".partial")
    connection_arguments, environment, passfile = _libpq_arguments(
        database_url,
        directory,
    )
    command = [
        "pg_dump",
        "--format=custom",
        "--no-owner",
        "--no-acl",
        "--file",
        str(partial_path),
        *connection_arguments,
    ]
    try:
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
        except FileNotFoundError:
            raise RuntimeError(
                "pg_dump is required to create PostgreSQL backups."
            ) from None
        if result.returncode != 0:
            raise RuntimeError(
                "pg_dump failed; credentials and server output were withheld."
            )
        if not partial_path.is_file() or partial_path.stat().st_size == 0:
            raise RuntimeError("pg_dump did not create a non-empty backup.")
        os.chmod(partial_path, 0o600)
        _verify_dump(partial_path, environment)
        with partial_path.open("rb") as backup_file:
            os.fsync(backup_file.fileno())
        os.replace(partial_path, backup_path)
        os.chmod(backup_path, 0o600)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if passfile is not None:
            passfile.unlink(missing_ok=True)
        partial_path.unlink(missing_ok=True)
    removed = _prune_old_backups(directory, retention_days)
    return {
        "status": "verified",
        "backup_path": str(backup_path),
        "bytes": backup_path.stat().st_size,
        "retention_days": retention_days,
        "expired_backups_removed": len(removed),
        "verified_with": "pg_restore --list",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create a mode-0600 PostgreSQL custom-format backup."
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_BACKUP_DIRECTORY),
    )
    parser.add_argument("--retention-days", type=int, default=30)
    arguments = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("Set DATABASE_URL to the PostgreSQL database to back up.")
    try:
        result = create_postgres_backup(
            database_url,
            arguments.output_dir,
            retention_days=arguments.retention_days,
        )
    except Exception as error:
        print(
            f"PostgreSQL backup failed ({type(error).__name__}); "
            "database details were withheld.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(
        f"PostgreSQL backup {result['status']}: {result['backup_path']} "
        f"({result['bytes']} bytes; retention={result['retention_days']} days; "
        f"expired_removed={result['expired_backups_removed']})"
    )


if __name__ == "__main__":
    main()

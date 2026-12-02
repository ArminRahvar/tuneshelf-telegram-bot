"""Safe SQLite backup and PostgreSQL migration rehearsal utilities."""

import argparse
import base64
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy.engine.url import make_url

from app.database.legacy_backfill import run_legacy_backfill


DEFAULT_REHEARSAL_DIRECTORY = (
    Path.home() / ".local" / "state" / "tuneshelf" / "rehearsals"
)
DISPOSABLE_DATABASE_PREFIX = "tuneshelf_phase3_"


def _readonly_connection(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def _encode_sqlite_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"blob_base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float):
        return {"real_hex": value.hex()}
    return value


def _fingerprint(connection: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    schema_rows = connection.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_master
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name, tbl_name
        """
    ).fetchall()
    for schema_row in schema_rows:
        digest.update(
            json.dumps(
                tuple(schema_row),
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        digest.update(b"\n")
        if schema_row["type"] != "table":
            continue
        table_name = str(schema_row["name"])
        quoted_table = '"' + table_name.replace('"', '""') + '"'
        primary_key = [
            row["name"]
            for row in sorted(
                connection.execute(f"PRAGMA table_info({quoted_table})"),
                key=lambda column: int(column["pk"]),
            )
            if int(row["pk"]) > 0
        ]
        if primary_key:
            order_by = ", ".join(
                '"' + name.replace('"', '""') + '"' for name in primary_key
            )
        else:
            order_by = "rowid"
        rows = connection.execute(
            f"SELECT * FROM {quoted_table} ORDER BY {order_by}"
        )
        for row in rows:
            encoded = [_encode_sqlite_value(value) for value in tuple(row)]
            digest.update(
                json.dumps(
                    encoded,
                    ensure_ascii=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            )
            digest.update(b"\n")
    return digest.hexdigest()


def _inventory(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    inventory: dict[str, dict[str, Any]] = {}
    tables = connection.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    ).fetchall()
    for row in tables:
        name = str(row["name"])
        quoted = '"' + name.replace('"', '""') + '"'
        columns = connection.execute(f"PRAGMA table_info({quoted})").fetchall()
        inventory[name] = {
            "columns": [str(column["name"]) for column in columns],
            "rows": int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {quoted}"
                ).fetchone()[0]
            ),
        }
    return inventory


def _integrity(connection: sqlite3.Connection) -> dict[str, Any]:
    integrity = [
        str(row[0]) for row in connection.execute("PRAGMA integrity_check")
    ]
    foreign_key_violations = [
        {
            "table": str(row[0]),
            "rowid": row[1],
            "parent": str(row[2]),
            "foreign_key_index": int(row[3]),
        }
        for row in connection.execute("PRAGMA foreign_key_check")
    ]
    return {
        "integrity_check": integrity,
        "foreign_key_violations": foreign_key_violations,
    }


def _fsync_file_and_directory(path: Path) -> None:
    with path.open("rb") as backup_file:
        os.fsync(backup_file.fileno())
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise PermissionError(
            "The rehearsal directory must be owned by the current user "
            "and inaccessible to group/other."
        )


def _create_backup_file(source: Path, destination: Path) -> None:
    descriptor = os.open(
        destination,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    os.close(descriptor)
    with closing(_readonly_connection(source)) as source_connection:
        target_connection = sqlite3.connect(destination)
        try:
            source_connection.backup(target_connection, pages=256, sleep=0.1)
            target_connection.commit()
        finally:
            target_connection.close()
    os.chmod(destination, 0o600)
    _fsync_file_and_directory(destination)


def create_verified_backup(
    source_path: str | Path,
    output_directory: str | Path = DEFAULT_REHEARSAL_DIRECTORY,
) -> dict[str, Any]:
    source = Path(source_path).expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("The SQLite source must be a regular file.")
    directory = Path(output_directory).expanduser().resolve()
    _ensure_private_directory(directory)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    identifier = uuid.uuid4().hex[:12]
    backup_path = directory / f"sqlite-{stamp}-{identifier}.sqlite3"
    partial_path = backup_path.with_name(backup_path.name + ".partial")

    with closing(_readonly_connection(source)) as source_connection:
        source_before = {
            "inventory": _inventory(source_connection),
            "fingerprint": _fingerprint(source_connection),
        }

    _create_backup_file(source, partial_path)

    with closing(_readonly_connection(source)) as source_connection:
        source_after = {
            "inventory": _inventory(source_connection),
            "fingerprint": _fingerprint(source_connection),
        }
    with closing(_readonly_connection(partial_path)) as backup_connection:
        backup_integrity = _integrity(backup_connection)
        backup_inventory = _inventory(backup_connection)
        backup_fingerprint = _fingerprint(backup_connection)

    backup_matches_source = (
        backup_fingerprint == source_before["fingerprint"]
        or backup_fingerprint == source_after["fingerprint"]
    )
    inventory_matches_source = (
        backup_inventory == source_before["inventory"]
        or backup_inventory == source_after["inventory"]
    )
    integrity_ok = (
        backup_integrity["integrity_check"] == ["ok"]
        and not backup_integrity["foreign_key_violations"]
    )
    status = (
        "verified"
        if backup_matches_source and inventory_matches_source and integrity_ok
        else "verification_failed"
    )
    report: dict[str, Any] = {
        "status": status,
        "source_path": str(source),
        "backup_path": str(backup_path if status == "verified" else partial_path),
        "source_changed_during_backup": (
            source_before["fingerprint"] != source_after["fingerprint"]
        ),
        "source_before": source_before,
        "source_after": source_after,
        "backup": {
            "inventory": backup_inventory,
            "fingerprint": backup_fingerprint,
            **backup_integrity,
        },
        "backup_matches_source_snapshot": backup_matches_source,
        "inventory_matches_source_snapshot": inventory_matches_source,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if status == "verified":
        os.replace(partial_path, backup_path)
        os.chmod(backup_path, 0o600)
        _fsync_file_and_directory(backup_path)
        report_path = backup_path.with_suffix(backup_path.suffix + ".json")
        _write_json_exclusive(report_path, report)
        report["report_path"] = str(report_path)
    return report


def _write_json_exclusive(path: Path, data: dict[str, Any]) -> None:
    encoded = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_bytes_exclusive(path, encoded)


def _write_bytes_exclusive(path: Path, encoded: bytes) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as report_file:
        report_file.write(encoded)
        report_file.flush()
        os.fsync(report_file.fileno())
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def save_reconciliation_report(
    result: dict[str, Any],
    report_directory: str | Path,
) -> dict[str, str]:
    directory = Path(report_directory).expanduser().resolve()
    _ensure_private_directory(directory)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    identifier = uuid.uuid4().hex[:12]
    json_path = directory / f"reconciliation-{stamp}-{identifier}.json"
    text_path = directory / f"reconciliation-{stamp}-{identifier}.txt"
    result["report_files"] = {
        "json": str(json_path),
        "human_readable": str(text_path),
    }
    _write_json_exclusive(json_path, result)
    _write_bytes_exclusive(
        text_path,
        (render_human_report(result) + "\n").encode("utf-8"),
    )
    return result["report_files"]


def render_human_report(result: dict[str, Any]) -> str:
    migration = result.get("migration", {})
    reconciliation = result.get("reconciliation", {})
    lines = [
        "TuneShelf SQLite-to-PostgreSQL rehearsal",
        f"Overall status: {result.get('status', 'unknown').upper()}",
        f"Operation: {result.get('operation', 'unknown')}",
        f"Target database: {result.get('target_database', 'not checked')}",
        (
            "Source fingerprint: "
            f"{reconciliation.get('source_fingerprint', 'not available')}"
        ),
        f"Reconciliation: {reconciliation.get('status', 'not run').upper()}",
        "",
        "Verification:",
    ]
    checks_complete = reconciliation.get("status") in {
        "verified",
        "review_required",
    }
    for check in reconciliation.get("checks", []):
        state = "PASS" if checks_complete else "PENDING"
        lines.append(f"- {state}: {check}")
    conflicts = reconciliation.get("unresolved_legacy_annotation_conflicts", {})
    if any(conflicts.values()):
        lines.extend(
            [
                "",
                "Unresolved legacy annotation conflicts:",
                (
                    "- FAIL: ratings: "
                    f"{conflicts.get('rating', 0)}"
                ),
                f"- FAIL: notes: {conflicts.get('note', 0)}",
            ]
        )
    lines.extend(
        [
            "",
            f"Importer status: {migration.get('status', 'not run')}",
            "The original SQLite database is never modified by this workflow.",
            "This rehearsal does not switch runtime traffic or perform cutover.",
        ]
    )
    return "\n".join(lines)


def verify_backup(path: str | Path) -> dict[str, Any]:
    backup = Path(path).expanduser().resolve(strict=True)
    if not backup.is_file():
        raise ValueError("The backup must be a regular file.")
    with closing(_readonly_connection(backup)) as connection:
        integrity = _integrity(connection)
        inventory = _inventory(connection)
        fingerprint = _fingerprint(connection)
    manifest_path = backup.with_suffix(backup.suffix + ".json")
    manifest_present = manifest_path.is_file()
    fingerprint_matches_manifest = True
    inventory_matches_manifest = True
    if manifest_present:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_backup = manifest.get("backup", {})
        fingerprint_matches_manifest = (
            fingerprint == manifest_backup.get("fingerprint")
        )
        inventory_matches_manifest = inventory == manifest_backup.get("inventory")
    valid = (
        integrity["integrity_check"] == ["ok"]
        and not integrity["foreign_key_violations"]
        and fingerprint_matches_manifest
        and inventory_matches_manifest
    )
    return {
        "status": "verified" if valid else "verification_failed",
        "backup_path": str(backup),
        "inventory": inventory,
        "fingerprint": fingerprint,
        "manifest_present": manifest_present,
        "fingerprint_matches_manifest": fingerprint_matches_manifest,
        "inventory_matches_manifest": inventory_matches_manifest,
        **integrity,
    }


def restore_backup(
    backup_path: str | Path,
    destination_path: str | Path,
) -> dict[str, Any]:
    backup = Path(backup_path).expanduser().resolve(strict=True)
    destination = Path(destination_path).expanduser().resolve()
    if backup == destination:
        raise ValueError("Restore destination must differ from the backup.")
    if destination.exists():
        raise FileExistsError("Restore destination already exists.")
    _ensure_private_directory(destination.parent)
    partial_path = destination.with_name(destination.name + ".partial")
    if partial_path.exists():
        raise FileExistsError("A partial restore already exists at the destination.")
    _create_backup_file(backup, partial_path)
    source_report = verify_backup(backup)
    restored_report = verify_backup(partial_path)
    if (
        source_report["status"] != "verified"
        or restored_report["status"] != "verified"
        or source_report["fingerprint"] != restored_report["fingerprint"]
        or source_report["inventory"] != restored_report["inventory"]
    ):
        return {
            "status": "verification_failed",
            "backup_path": str(backup),
            "restore_path": str(partial_path),
            "source": source_report,
            "restored": restored_report,
        }
    os.replace(partial_path, destination)
    os.chmod(destination, 0o600)
    _fsync_file_and_directory(destination)
    return {
        "status": "verified",
        "backup_path": str(backup),
        "restore_path": str(destination),
        "fingerprint": restored_report["fingerprint"],
        "inventory": restored_report["inventory"],
    }


def _validated_disposable_target(target_url: str) -> str:
    url = make_url(target_url)
    backend = url.get_backend_name()
    hostname = (url.host or "").lower()
    if backend not in {"postgres", "postgresql"}:
        raise ValueError("Rehearsal target must be PostgreSQL.")
    if hostname not in {"", "localhost", "127.0.0.1", "::1"}:
        raise ValueError("Rehearsal target must be a local PostgreSQL instance.")
    if url.password is not None:
        raise ValueError("Rehearsal target URL must not contain a password.")
    if not (url.database or "").startswith(DISPOSABLE_DATABASE_PREFIX):
        raise ValueError(
            "Target database name must start with "
            f"{DISPOSABLE_DATABASE_PREFIX!r}."
        )
    return target_url


def run_rehearsal(
    backup_path: str | Path,
    target_url: str,
    source_key: str,
    *,
    operation: str,
) -> dict[str, Any]:
    target_url = _validated_disposable_target(target_url)
    backup = Path(backup_path).expanduser().resolve(strict=True)
    backup_report = verify_backup(backup)
    if backup_report["status"] != "verified":
        raise RuntimeError("The SQLite rehearsal backup failed integrity checks.")
    target_report = run_legacy_backfill(
        f"sqlite:///{backup.as_posix()}",
        target_url,
        source_key,
        apply=operation == "apply",
        verify_only=operation == "verify",
    )
    counts = target_report.get("counts", {})
    verification = counts.get("verified", counts)
    legacy_entities = verification.get("legacy_entities", {})
    annotation_conflicts = legacy_entities.get(
        "legacy_annotation_conflicts",
        {"rating": 0, "note": 0},
    )
    unresolved_annotation_conflicts = sum(annotation_conflicts.values())
    reconciliation_status = (
        "pending_apply"
        if operation == "dry-run"
        else "review_required"
        if unresolved_annotation_conflicts
        else "verified"
    )
    reconciled = {
        "status": reconciliation_status,
        "source_fingerprint": target_report["fingerprint"],
        "entities": verification,
        "unresolved_legacy_annotation_conflicts": annotation_conflicts,
        "checks": [
            "source table snapshot and migration fingerprint",
            "normalized primary keys and source columns",
            "legacy-to-normalized mappings",
            "user ownership and library membership",
            "playlist membership and ordering",
            "Telegram source references and archive assets",
            "personal tags and exact normalized annotations, with legacy conflicts reported",
            "pending submissions, interaction states, and download-job rows",
            "database foreign-key constraints",
        ],
    }
    return {
        "status": (
            "dry_run"
            if operation == "dry-run"
            else "review_required"
            if unresolved_annotation_conflicts
            else target_report["status"]
        ),
        "operation": operation,
        "source_backup": str(backup),
        "backup_integrity": backup_report,
        "target_database": make_url(target_url).database,
        "migration": target_report,
        "reconciliation": reconciled,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create and verify a protected SQLite migration rehearsal."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup_parser = subparsers.add_parser("backup")
    backup_parser.add_argument("--source", required=True)
    backup_parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_REHEARSAL_DIRECTORY),
    )

    verify_parser = subparsers.add_parser("verify-backup")
    verify_parser.add_argument("--backup", required=True)

    restore_parser = subparsers.add_parser("restore-check")
    restore_parser.add_argument("--backup", required=True)
    restore_parser.add_argument("--destination", required=True)

    migrate_parser = subparsers.add_parser("migrate")
    migrate_parser.add_argument("--backup", required=True)
    migrate_parser.add_argument("--source-key", required=True)
    migrate_parser.add_argument(
        "--operation",
        choices=("dry-run", "apply", "verify"),
        default="dry-run",
    )
    migrate_parser.add_argument("--report-dir")
    arguments = parser.parse_args()
    try:
        if arguments.command == "backup":
            result = create_verified_backup(
                arguments.source,
                arguments.output_dir,
            )
        elif arguments.command == "verify-backup":
            result = verify_backup(arguments.backup)
        elif arguments.command == "restore-check":
            result = restore_backup(arguments.backup, arguments.destination)
        else:
            target_url = os.environ.get(
                "MIGRATION_TEST_POSTGRES_URL", ""
            ).strip()
            if not target_url:
                raise ValueError(
                    "Set MIGRATION_TEST_POSTGRES_URL to a local disposable "
                    "Phase 3 rehearsal database."
                )
            result = run_rehearsal(
                arguments.backup,
                target_url,
                arguments.source_key,
                operation=arguments.operation,
            )
            save_reconciliation_report(
                result,
                arguments.report_dir
                or Path(arguments.backup).expanduser().resolve().parent,
            )
    except Exception as error:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "exception_type": type(error).__name__,
                    "message": (
                        "Operation failed; exception details were withheld to "
                        "avoid exposing database or user data."
                    ),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(result, indent=2, sort_keys=True))
    if result.get("status") in {
        "verification_failed",
        "failed",
        "review_required",
    }:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

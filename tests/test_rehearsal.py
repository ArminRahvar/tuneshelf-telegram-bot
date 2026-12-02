import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database.rehearsal import (
    _validated_disposable_target,
    create_verified_backup,
    restore_backup,
    run_rehearsal,
    save_reconciliation_report,
    verify_backup,
)
from database import Database


class SQLiteBackupRehearsalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.source = self.root / "source.sqlite3"
        Database(self.source)
        self.output = self.root / "private-backups"
        self.output.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_backup_is_integral_private_and_restores_identically(self) -> None:
        backup_report = create_verified_backup(self.source, self.output)
        self.assertEqual(backup_report["status"], "verified")
        backup = Path(backup_report["backup_path"])
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            backup_report["backup"]["fingerprint"],
            backup_report["source_before"]["fingerprint"],
        )
        self.assertEqual(
            set(backup_report["source_before"]["inventory"]),
            set(backup_report["backup"]["inventory"]),
        )

        restored = self.root / "restored.sqlite3"
        restore_report = restore_backup(backup, restored)
        self.assertEqual(restore_report["status"], "verified")
        self.assertEqual(
            restore_report["fingerprint"],
            backup_report["backup"]["fingerprint"],
        )
        self.assertEqual(verify_backup(restored)["status"], "verified")

    def test_backup_verification_detects_post_creation_changes(self) -> None:
        backup_report = create_verified_backup(self.source, self.output)
        backup = Path(backup_report["backup_path"])
        with sqlite3.connect(backup) as connection:
            connection.execute(
                "INSERT INTO users (telegram_user_id) VALUES (123456789)"
            )
        verification = verify_backup(backup)
        self.assertEqual(verification["status"], "verification_failed")
        self.assertTrue(verification["integrity_check"] == ["ok"])
        self.assertFalse(verification["fingerprint_matches_manifest"])

    def test_unavailable_postgresql_fails_before_migration_and_preserves_backup(self) -> None:
        backup_report = create_verified_backup(self.source, self.output)
        backup = Path(backup_report["backup_path"])
        before = backup.read_bytes()
        with self.assertRaises(Exception):
            run_rehearsal(
                backup,
                "postgresql://armin@127.0.0.1:1/"
                "tuneshelf_phase3_unavailable",
                "unavailable-target-test",
                operation="apply",
            )
        self.assertEqual(backup.read_bytes(), before)

    def test_backup_does_not_change_source(self) -> None:
        before = self.source.read_bytes()
        create_verified_backup(self.source, self.output)
        self.assertEqual(self.source.read_bytes(), before)

    def test_reconciliation_report_is_machine_and_human_readable(self) -> None:
        result = {
            "status": "review_required",
            "operation": "verify",
            "target_database": "tuneshelf_phase3_rehearsal",
            "migration": {"status": "verified"},
            "reconciliation": {
                "status": "review_required",
                "source_fingerprint": "a" * 64,
                "unresolved_legacy_annotation_conflicts": {
                    "rating": 1,
                    "note": 0,
                },
                "checks": ["record identifiers and relationships"],
            },
        }
        paths = save_reconciliation_report(result, self.output)
        json_path = Path(paths["json"])
        text_path = Path(paths["human_readable"])
        self.assertIn('"review_required"', json_path.read_text(encoding="utf-8"))
        self.assertIn("Overall status: REVIEW_REQUIRED", text_path.read_text())
        self.assertEqual(json_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(text_path.stat().st_mode & 0o777, 0o600)

    def test_postgresql_target_must_be_named_local_disposable_without_password(self) -> None:
        target = "postgresql://armin@localhost/tuneshelf_phase3_rehearsal"
        self.assertEqual(_validated_disposable_target(target), target)
        for unsafe in (
            "postgresql://armin@localhost/production",
            "postgresql://armin:secret@localhost/tuneshelf_phase3_rehearsal",
            "postgresql://armin@db.example.com/tuneshelf_phase3_rehearsal",
            "sqlite:///tuneshelf_phase3_rehearsal.sqlite3",
        ):
            with self.subTest(target=unsafe):
                with self.assertRaises(ValueError):
                    _validated_disposable_target(unsafe)


if __name__ == "__main__":
    unittest.main()

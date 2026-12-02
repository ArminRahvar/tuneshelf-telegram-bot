import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app.database.postgres_backup import (
    _libpq_arguments,
    _prune_old_backups,
    create_postgres_backup,
)


class PostgreSQLBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.backups = self.root / "backups"
        self.backups.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_password_is_written_to_short_lived_private_pgpass_not_arguments(self) -> None:
        arguments, environment, passfile = _libpq_arguments(
            "postgresql://backup-user:private%3Asecret@localhost:5432/library",
            self.backups,
        )
        self.assertNotIn("private:secret", arguments)
        self.assertNotIn("PGPASSWORD", environment)
        self.assertEqual(environment["PGPASSFILE"], str(passfile))
        assert passfile is not None
        self.assertEqual(passfile.stat().st_mode & 0o777, 0o600)
        self.assertIn("private\\:secret", passfile.read_text())
        passfile.unlink()

    def test_backup_creation_verifies_archive_and_applies_scoped_retention(self) -> None:
        old_backup = self.backups / (
            "tuneshelf-postgres-20200101T000000Z-0123456789ab.dump"
        )
        old_backup.write_bytes(b"old")
        old_time = datetime.now(timezone.utc) - timedelta(days=40)
        os.utime(old_backup, (old_time.timestamp(), old_time.timestamp()))
        unrelated = self.backups / "do-not-delete.dump"
        unrelated.write_bytes(b"keep")
        os.utime(unrelated, (old_time.timestamp(), old_time.timestamp()))

        def fake_run(arguments, **_kwargs):
            if arguments[0] == "pg_dump":
                output_path = Path(arguments[arguments.index("--file") + 1])
                output_path.write_bytes(b"custom-format-fixture")
                return type("Result", (), {"returncode": 0})()
            return type(
                "Result",
                (),
                {"returncode": 0, "stdout": "; Archive created at"},
            )()

        with patch(
            "app.database.postgres_backup.subprocess.run",
            side_effect=fake_run,
        ) as run:
            result = create_postgres_backup(
                "postgresql://backup-user@localhost:5432/library",
                self.backups,
                retention_days=30,
            )
        backup = Path(result["backup_path"])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertFalse(old_backup.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(run.call_count, 2)

    def test_backup_requires_a_postgresql_url(self) -> None:
        with self.assertRaises(ValueError):
            create_postgres_backup(
                "sqlite:///not-postgresql.sqlite3",
                self.backups,
            )


if __name__ == "__main__":
    unittest.main()

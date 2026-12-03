import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


ROOT = Path(__file__).resolve().parents[1]


class TrackIdentityMigrationTests(unittest.TestCase):
    def test_backfills_only_valid_identifiers_and_preserves_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "migration.sqlite3"
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option(
                "sqlalchemy.url",
                f"sqlite:///{database_path}",
            )
            with patch.dict(
                os.environ,
                {"DATABASE_URL": f"sqlite:///{database_path}"},
            ):
                command.upgrade(config, "f7d91a2c6e40")

            engine = create_engine(f"sqlite:///{database_path}")
            try:
                with engine.begin() as connection:
                    connection.execute(
                        text(
                            "INSERT INTO catalog_tracks "
                            "(title, isrc, musicbrainz_recording_id) VALUES "
                            "('First', 'us-rc1-76-07839', "
                            "'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'), "
                            "('Second', 'USRC17607839', NULL), "
                            "('Invalid', 'not-an-isrc', 'not-an-mbid')"
                        )
                    )
            finally:
                engine.dispose()

            with self.assertWarnsRegex(RuntimeWarning, "preserved 1 conflicting"):
                with patch.dict(
                    os.environ,
                    {"DATABASE_URL": f"sqlite:///{database_path}"},
                ):
                    command.upgrade(config, "head")

            engine = create_engine(f"sqlite:///{database_path}")
            try:
                with engine.connect() as connection:
                    identifiers = connection.execute(
                        text(
                            "SELECT namespace, normalized_value, track_id, status "
                            "FROM catalog_track_identifiers "
                            "ORDER BY namespace, normalized_value"
                        )
                    ).all()
                    track_count = connection.execute(
                        text("SELECT count(*) FROM catalog_tracks")
                    ).scalar_one()
            finally:
                engine.dispose()

            self.assertEqual(
                identifiers,
                [
                    ("isrc", "USRC17607839", None, "conflict"),
                    (
                        "musicbrainz_recording",
                        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                        1,
                        "confirmed",
                    ),
                ],
            )
            self.assertEqual(track_count, 3)


if __name__ == "__main__":
    unittest.main()

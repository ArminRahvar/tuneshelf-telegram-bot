import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app.database.engine import create_database_engine
from app.database.models import (
    CatalogTrack,
    LibraryEntry,
    PlaylistItem,
    User,
    UserPlaylist,
)
from database import Database


ROOT = Path(__file__).resolve().parents[1]


class ModelMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.directory.name) / "tuneshelf.sqlite3"

    def tearDown(self) -> None:
        self.directory.cleanup()

    def _upgrade(self) -> None:
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            command.upgrade(config, "head")

    def _upgrade_to(self, revision: str) -> None:
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            command.upgrade(config, revision)

    def test_source_collision_preflight_stops_migration_without_modifying_jobs(self) -> None:
        self._upgrade_to("b8c2e0d4f631")
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "INSERT INTO users (telegram_user_id) VALUES (?)",
                (42,),
            )
            for job_id, source_url in (
                (1, "https://youtube.com/watch?v=abc123DEF_-"),
                (2, "https://music.youtube.com/watch?v=abc123DEF_-"),
            ):
                connection.execute(
                    """
                    INSERT INTO download_jobs (
                        id, user_id, source_url, status, progress, attempt_count
                    ) VALUES (?, ?, ?, 'pending', 0, 0)
                    """,
                    (job_id, 42, source_url),
                )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "job IDs only"):
            self._upgrade()

        connection = sqlite3.connect(self.database_path)
        try:
            jobs = connection.execute(
                "SELECT id, status FROM download_jobs ORDER BY id"
            ).fetchall()
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(download_jobs)")
            }
            revision = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(jobs, [(1, "pending"), (2, "pending")])
        self.assertNotIn("source_hash", columns)
        self.assertEqual(revision, "b8c2e0d4f631")

    def test_legacy_uploading_job_becomes_delivery_unknown(self) -> None:
        self._upgrade_to("b8c2e0d4f631")
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "INSERT INTO users (telegram_user_id) VALUES (?)",
                (42,),
            )
            connection.execute(
                """
                INSERT INTO download_jobs (
                    id, user_id, source_url, status, progress, attempt_count
                ) VALUES (1, 42, ?, 'uploading', 95, 1)
                """,
                ("https://example.test/audio",),
            )
            connection.commit()
        finally:
            connection.close()
        self._upgrade()

        connection = sqlite3.connect(self.database_path)
        try:
            status, key_hash = connection.execute(
                "SELECT status, source_hash FROM download_jobs WHERE id = 1"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(status, "delivery_unknown")
        self.assertEqual(len(key_hash), 64)

    def test_only_unambiguous_legacy_youtube_sources_are_backfilled(self) -> None:
        self._upgrade_to("b8c2e0d4f631")
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                """
                INSERT INTO catalog_tracks (
                    id, title, source_provider, source_identifier
                ) VALUES
                    (1, 'Unique source', 'youtube_music',
                     'https://music.youtube.com/watch?v=abc123DEF_-'),
                    (2, 'Conflict A', 'youtube_music',
                     'https://youtube.com/watch?v=def456GHI_-'),
                    (3, 'Conflict B', 'youtube_music',
                     'https://music.youtube.com/watch?v=def456GHI_-')
                """
            )
            connection.commit()
        finally:
            connection.close()
        self._upgrade()

        connection = sqlite3.connect(self.database_path)
        try:
            sources = connection.execute(
                """
                SELECT canonical_identifier, track_id, mapping_status
                FROM track_sources ORDER BY canonical_identifier
                """
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(
            sources,
            [
                ("abc123DEF_-", 1, "confirmed"),
                ("def456GHI_-", None, "conflict"),
            ],
        )

    def test_new_migration_refuses_data_destructive_downgrade(self) -> None:
        self._upgrade()
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            with self.assertRaisesRegex(RuntimeError, "intentionally irreversible"):
                command.downgrade(config, "b8c2e0d4f631")

        connection = sqlite3.connect(self.database_path)
        try:
            revision = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
        self.assertEqual(revision, "c4d2e8a17b60")
        self.assertIn("track_sources", tables)
        self.assertIn("download_delivery_attempts", tables)
        self.assertIn("catalog_track_identifiers", tables)

    def test_database_initialization_applies_alembic_schema(self) -> None:
        Database(self.database_path)

        connection = sqlite3.connect(self.database_path)
        try:
            revision = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()

        self.assertEqual(revision, "c4d2e8a17b60")
        self.assertIn("archive_assets", tables)
        self.assertIn("download_jobs", tables)
        self.assertIn("track_sources", tables)
        self.assertIn("download_delivery_attempts", tables)
        self.assertIn("catalog_track_identifiers", tables)
        self.assertIn("pending_track_submissions", tables)
        self.assertIn("user_interaction_states", tables)

    def test_startup_imports_legacy_archive_assets(self) -> None:
        legacy_database = Database.__new__(Database)
        legacy_database.path = str(self.database_path)
        legacy_database.migrate()
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                """
                INSERT INTO telegram_archive_assets (
                    telegram_file_unique_id, archive_chat_id, archive_message_id,
                    telegram_file_id, media_type, original_filename
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("legacy-file", -10012345, 99, "legacy-telegram-id", "audio", "song.mp3"),
            )
            connection.commit()
        finally:
            connection.close()

        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            command.upgrade(config, "bc917af50d62")

        Database(self.database_path)
        connection = sqlite3.connect(self.database_path)
        try:
            asset = connection.execute(
                """
                SELECT track_id, archive_chat_id, archive_message_id,
                       telegram_file_unique_id, original_filename
                FROM archive_assets
                """
            ).fetchone()
        finally:
            connection.close()

        self.assertEqual(
            asset,
            (None, -10012345, 99, "legacy-file", "song.mp3"),
        )

        repository = Database(self.database_path)
        self.assertTrue(
            repository.save_shared_archive_asset(
                -10012345,
                99,
                "legacy-file",
                "audio",
                title="Recovered legacy track",
                performer="Recovered artist",
            )
        )
        connection = sqlite3.connect(self.database_path)
        try:
            linked_asset = connection.execute(
                """
                SELECT track_id, archive_message_id
                FROM archive_assets WHERE telegram_file_unique_id = ?
                """,
                ("legacy-file",),
            ).fetchone()
        finally:
            connection.close()

        self.assertIsNotNone(linked_asset[0])
        self.assertEqual(linked_asset[1], 99)

    def test_startup_backfills_legacy_tracks_into_independent_library(self) -> None:
        legacy_database = Database.__new__(Database)
        legacy_database.path = str(self.database_path)
        legacy_database.migrate()
        legacy_database.create_playlist(42, "Old favorites")
        legacy_database.add_track(
            42,
            "Old favorites",
            42,
            101,
            "Legacy track",
            "Legacy artist",
            "audio",
            "legacy-file",
            musicbrainz_recording_id="legacy-recording",
        )

        upgraded = Database(self.database_path)
        repository = upgraded.library_repository
        try:
            track = repository.list_library(42, 10)[0]
            self.assertEqual(track["title"], "Legacy track")
            self.assertEqual(track["playlist_name"], "Old favorites")
            self.assertTrue(track["is_playable"])
            self.assertEqual(
                repository.list_tracks_by_id(
                    42, int(repository.list_playlists(42)[0]["id"])
                )[0]["id"],
                track["id"],
            )
        finally:
            repository.close()

        restarted = Database(self.database_path)
        repository = restarted.library_repository
        try:
            self.assertEqual(len(repository.list_library(42, 10)), 1)
        finally:
            repository.close()

    def test_fresh_migration_is_additive_and_refuses_destructive_downgrade(self) -> None:
        self._upgrade()
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            command.check(config)
        engine = create_database_engine(f"sqlite:///{self.database_path.as_posix()}")
        try:
            tables = set(inspect(engine).get_table_names())
            self.assertTrue(
                {
                    "users",
                    "catalog_tracks",
                    "archive_assets",
                    "library_entries",
                    "user_playlists",
                    "playlist_items",
                    "telegram_source_references",
                    "user_track_metadata",
                }.issubset(tables)
            )
            with engine.begin() as connection:
                connection.execute(
                    User.__table__.insert().values(telegram_user_id=42)
                )
        finally:
            engine.dispose()

        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            with self.assertRaisesRegex(RuntimeError, "intentionally irreversible"):
                command.downgrade(config, "base")

        connection = sqlite3.connect(self.database_path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("users", tables)
            self.assertIn("catalog_tracks", tables)
            self.assertEqual(
                connection.execute(
                    "SELECT telegram_user_id FROM users"
                ).fetchone(),
                (42,),
            )
        finally:
            connection.close()

    def test_existing_sqlite_data_survives_upgrade_and_refused_downgrade(self) -> None:
        legacy_database = Database(self.database_path)
        legacy_database.create_playlist(7, "Favorites")
        legacy_database.add_track(
            7, "Favorites", 7, 17, "Legacy track", "Artist", "audio", "legacy-file"
        )

        self._upgrade()

        tracks = legacy_database.list_tracks(7, "Favorites")
        self.assertEqual([track["title"] for track in tracks], ["Legacy track"])
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            command.check(config)
        connection = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                8,
            )
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("catalog_tracks", tables)
            self.assertIn("tracks", tables)
        finally:
            connection.close()

        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"DATABASE_URL": f"sqlite:///{self.database_path.as_posix()}"},
        ):
            with self.assertRaisesRegex(RuntimeError, "intentionally irreversible"):
                command.downgrade(config, "base")

        self.assertEqual(
            legacy_database.list_tracks(7, "Favorites")[0]["title"],
            "Legacy track",
        )

    def test_playlist_item_cannot_reference_another_users_library_track(self) -> None:
        self._upgrade()
        engine = create_database_engine(f"sqlite:///{self.database_path.as_posix()}")
        try:
            with engine.begin() as connection:
                connection.execute(
                    User.__table__.insert(),
                    [
                        {"telegram_user_id": 1},
                        {"telegram_user_id": 2},
                    ],
                )
                connection.execute(
                    CatalogTrack.__table__.insert(),
                    [
                        {"id": 101, "title": "User one's track"},
                        {"id": 202, "title": "User two's track"},
                    ],
                )
                connection.execute(
                    LibraryEntry.__table__.insert(),
                    [
                        {"user_id": 1, "track_id": 101},
                        {"user_id": 2, "track_id": 202},
                    ],
                )
                playlist_result = connection.execute(
                    UserPlaylist.__table__.insert().values(
                        user_id=1,
                        name="Favorites",
                    )
                )
                playlist_id = playlist_result.inserted_primary_key[0]
                connection.execute(
                    PlaylistItem.__table__.insert().values(
                        playlist_id=playlist_id,
                        track_id=101,
                        user_id=1,
                        position=0,
                    )
                )

            with self.assertRaises(IntegrityError):
                with engine.begin() as connection:
                    connection.execute(
                        UserPlaylist.__table__.insert().values(
                            user_id=1,
                            name="  ",
                        )
                    )

            with self.assertRaises(IntegrityError):
                with engine.begin() as connection:
                    connection.execute(
                        UserPlaylist.__table__.insert().values(
                            user_id=1,
                            name="favorites",
                        )
                    )

            with self.assertRaises(IntegrityError):
                with engine.begin() as connection:
                    connection.execute(
                        PlaylistItem.__table__.insert().values(
                            playlist_id=playlist_id,
                            track_id=202,
                            user_id=1,
                            position=1,
                        )
                    )
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()

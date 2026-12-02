import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.database.models import PendingTrack, User, UserState
from app.database.engine import create_database_engine


ROOT = Path(__file__).resolve().parents[1]


class RuntimeStateMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.directory.name) / "state-migration.sqlite3"
        self.database_url = f"sqlite:///{self.database_path.as_posix()}"
        self.config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(os.environ, {"DATABASE_URL": self.database_url}):
            command.upgrade(self.config, "d9e64c0a3b71")
        self._create_legacy_state_rows()

    def tearDown(self) -> None:
        self.directory.cleanup()

    def _create_legacy_state_rows(self) -> None:
        engine = create_database_engine(self.database_url)
        try:
            with engine.begin() as connection:
                connection.execute(
                    User.__table__.insert().values(telegram_user_id=777)
                )
        finally:
            engine.dispose()
        with sqlite3.connect(self.database_path) as connection:
            connection.executescript(
                """
                CREATE TABLE pending_tracks (
                    user_id INTEGER NOT NULL,
                    source_chat_id INTEGER NOT NULL,
                    source_message_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    performer TEXT,
                    media_type TEXT NOT NULL,
                    file_unique_id TEXT,
                    release_title TEXT,
                    musicbrainz_recording_id TEXT,
                    telegram_file_id TEXT,
                    duration_seconds INTEGER,
                    mime_type TEXT,
                    original_filename TEXT,
                    release_year INTEGER,
                    PRIMARY KEY (user_id, source_chat_id, source_message_id)
                );
                CREATE TABLE user_states (
                    user_id INTEGER PRIMARY KEY,
                    action TEXT NOT NULL
                );
                INSERT INTO pending_tracks VALUES (
                    777, -100, 901, 'Pending title', 'Pending artist', 'audio',
                    'unique-file', 'Release', 'recording-id', 'telegram-file',
                    234, 'audio/mpeg', 'pending.mp3', 2025
                );
                INSERT INTO user_states VALUES (
                    777, 'search_results:[{\"id\":\"state-fixture\"}]'
                );
                """
            )

    def test_upgrade_copies_all_pending_fields_and_state_verbatim(self) -> None:
        with patch.dict(os.environ, {"DATABASE_URL": self.database_url}):
            command.upgrade(self.config, "head")

        engine = create_database_engine(self.database_url)
        try:
            with engine.connect() as connection:
                pending = connection.execute(
                    select(PendingTrack.__table__)
                ).mappings().one()
                state = connection.execute(
                    select(UserState.__table__)
                ).mappings().one()
                self.assertEqual(
                    (
                        pending["user_id"],
                        pending["source_chat_id"],
                        pending["source_message_id"],
                        pending["title"],
                        pending["performer"],
                        pending["media_type"],
                        pending["file_unique_id"],
                        pending["release_title"],
                        pending["musicbrainz_recording_id"],
                        pending["telegram_file_id"],
                        pending["duration_seconds"],
                        pending["mime_type"],
                        pending["original_filename"],
                        pending["release_year"],
                    ),
                    (
                        777,
                        -100,
                        901,
                        "Pending title",
                        "Pending artist",
                        "audio",
                        "unique-file",
                        "Release",
                        "recording-id",
                        "telegram-file",
                        234,
                        "audio/mpeg",
                        "pending.mp3",
                        2025,
                    ),
                )
                self.assertEqual(
                    state["action"],
                    'search_results:[{"id":"state-fixture"}]',
                )
        finally:
            engine.dispose()

        with sqlite3.connect(self.database_path) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT title FROM pending_tracks"
                ).fetchone(),
                ("Pending title",),
            )
            self.assertEqual(
                connection.execute("SELECT action FROM user_states").fetchone(),
                ('search_results:[{"id":"state-fixture"}]',),
            )

    def test_conflicting_target_state_aborts_without_changing_legacy_rows(self) -> None:
        with create_database_engine(self.database_url).begin() as connection:
            connection.execute(
                PendingTrack.__table__.insert().values(
                    user_id=777,
                    source_chat_id=-100,
                    source_message_id=901,
                    title="Conflicting target title",
                    media_type="audio",
                )
            )
        with patch.dict(os.environ, {"DATABASE_URL": self.database_url}):
            with self.assertRaisesRegex(RuntimeError, "target row conflicts"):
                command.upgrade(self.config, "head")

        with sqlite3.connect(self.database_path) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT title FROM pending_tracks"
                ).fetchone(),
                ("Pending title",),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone(),
                ("d9e64c0a3b71",),
            )


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from archive import PersonalMusicArchive, TelegramMessageReference, TrackMetadata
from app.database.library_repository import TrackIdentityConflictError
from app.database.source_identity import ProviderIdentityValidationError
from app.database.models import CatalogTrack, CatalogTrackIdentifier, TrackSource
from database import Database


class LibraryRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.directory.name) / "library.sqlite3")
        self.repository = self.database.library_repository

    def tearDown(self) -> None:
        self.repository.close()
        self.directory.cleanup()

    def test_audio_is_saved_to_library_without_playlist_membership(self) -> None:
        saved = PersonalMusicArchive(self.database).save_audio(
            42,
            TrackMetadata(
                "Track",
                performer="Artist",
                release_title="Album",
                duration_seconds=180,
                musicbrainz_recording_id="recording-42",
            ),
            TelegramMessageReference(
                -100123,
                81,
                "audio",
                telegram_file_id="sendable-42",
                telegram_file_unique_id="unique-42",
            ),
        )

        track_id, added_to_library, added_to_playlist = saved
        self.assertTrue(added_to_library)
        self.assertFalse(added_to_playlist)
        track = self.repository.get_track(42, track_id)
        self.assertEqual(track["title"], "Track")
        self.assertEqual(track["performer"], "Artist")
        self.assertIsNone(track["playlist_id"])
        self.assertTrue(track["is_playable"])
        self.assertEqual(
            self.repository.get_available_message_reference(42, track_id)[
                "source_message_id"
            ],
            81,
        )
        self.assertIsNone(self.repository.get_track(99, track_id))

    def test_playlist_membership_is_independent_and_removal_keeps_library_track(self) -> None:
        self.assertTrue(self.repository.create_playlist(42, "Favorites"))
        playlist_id = self.repository.list_playlists(42)[0]["id"]
        track_id, added, _ = self.repository.add_audio_to_library(
            42,
            100,
            9,
            "Track",
            "Artist",
            "audio",
            "file-9",
        )
        self.assertTrue(added)
        self.assertTrue(
            self.repository.add_track_to_collection(42, track_id, playlist_id)
        )
        self.assertFalse(
            self.repository.add_track_to_collection(42, track_id, playlist_id)
        )
        self.assertEqual(
            self.repository.list_tracks_by_id(42, playlist_id)[0]["id"],
            track_id,
        )
        self.assertTrue(self.repository.remove_track_by_id(42, playlist_id, track_id))
        self.assertEqual(self.repository.list_tracks_by_id(42, playlist_id), [])
        self.assertIsNotNone(self.repository.get_track(42, track_id))
        self.assertEqual(self.repository.list_library(42)[0]["id"], track_id)

    def test_exact_file_reuse_prevents_duplicate_library_membership(self) -> None:
        first = self.repository.add_audio_to_library(
            42, 100, 9, "Original title", "Artist", "audio", "stable-file"
        )
        second = self.repository.add_audio_to_library(
            42, 101, 10, "Different title", "Other artist", "audio", "stable-file"
        )

        self.assertEqual(first[0], second[0])
        self.assertTrue(first[1])
        self.assertFalse(second[1])
        self.assertEqual(len(self.repository.list_library(42)), 1)
        self.assertEqual(
            len(self.repository.list_message_references(42, first[0])),
            2,
        )

    def test_metadata_edits_are_private_when_catalog_track_is_shared(self) -> None:
        first = self.repository.add_audio_to_library(
            42,
            100,
            9,
            "Canonical title",
            "Canonical artist",
            "audio",
            "first-file",
            musicbrainz_recording_id="shared-recording",
        )
        second = self.repository.add_audio_to_library(
            43,
            101,
            10,
            "Different upload title",
            "Different artist",
            "audio",
            "second-file",
            musicbrainz_recording_id="shared-recording",
        )
        self.assertEqual(first[0], second[0])

        self.assertTrue(
            self.repository.update_track_metadata(
                42, first[0], "Private title", "Private artist"
            )
        )

        self.assertEqual(self.repository.get_track(42, first[0])["title"], "Private title")
        self.assertEqual(
            self.repository.get_track(42, first[0])["performer"], "Private artist"
        )
        self.assertEqual(self.repository.get_track(43, second[0])["title"], "Canonical title")
        self.assertEqual(
            self.repository.get_track(43, second[0])["performer"], "Canonical artist"
        )

    def test_metadata_provider_reference_is_reused_between_library_owners(self) -> None:
        provider_url = "https://music.youtube.com/watch?v=video-id"
        first_id = self.repository.create_metadata_only_track(
            42,
            "Provider track",
            "Artist",
            provider_url=provider_url,
            source_provider="youtube_music",
        )
        second_id = self.repository.create_metadata_only_track(
            43,
            "Provider track",
            "Artist",
            provider_url=provider_url,
            source_provider="youtube_music",
        )

        self.assertEqual(first_id, second_id)
        self.assertIsNotNone(self.repository.get_track(42, first_id))
        self.assertIsNotNone(self.repository.get_track(43, second_id))
        with self.repository.engine.connect() as connection:
            source_provider, source_identifier = connection.execute(
                select(
                    CatalogTrack.source_provider,
                    CatalogTrack.source_identifier,
                ).where(CatalogTrack.id == first_id)
            ).one()
        self.assertEqual(source_provider, "youtube_music")
        self.assertEqual(source_identifier, provider_url)


    def test_metadata_only_youtube_source_is_reused_by_download_resolution(self) -> None:
        source_url = "https://music.youtube.com/watch?v=abc123DEF_-"
        track_id = self.repository.create_metadata_only_track(
            42,
            "Source track",
            "Artist",
            provider_url=source_url,
            source_provider="youtube_music",
            source_identifier="abc123DEF_-",
        )

        resolved_id = self.repository.resolve_download_track(
            source_url,
            title="Extracted title",
            performer="Different extractor artist",
        )

        self.assertEqual(resolved_id, track_id)
        self.assertEqual(
            len(self.repository.list_library(42, limit=20)),
            1,
        )

    def test_metadata_only_mismatch_fails_before_persisting_identity(self) -> None:
        with self.assertRaises(ProviderIdentityValidationError):
            self.repository.create_metadata_only_track(
                42,
                "Mismatched source",
                provider_url="https://music.youtube.com/watch?v=abc123DEF_-",
                source_provider="youtube_music",
                source_identifier="xyz123DEF_-",
            )

        with self.repository.engine.connect() as connection:
            self.assertEqual(
                connection.execute(select(CatalogTrack.id)).all(),
                [],
            )
            self.assertEqual(
                connection.execute(select(TrackSource.id)).all(),
                [],
            )

    def test_download_youtube_mismatch_fails_before_persisting_identity(self) -> None:
        with self.assertRaises(ProviderIdentityValidationError):
            self.repository.resolve_download_track(
                "https://youtube.com/watch?v=abc123DEF_-",
                title="Mismatched source",
                source_provider="youtube",
                source_identifier="xyz123DEF_-",
            )

        with self.repository.engine.connect() as connection:
            self.assertEqual(
                connection.execute(select(CatalogTrack.id)).all(),
                [],
            )
            self.assertEqual(
                connection.execute(select(TrackSource.id)).all(),
                [],
            )

    def test_conflicting_recording_identity_is_rejected_without_remapping_source(self) -> None:
        source_url = "https://music.youtube.com/watch?v=abc123DEF_-"
        first_id = self.repository.create_metadata_only_track(
            42,
            "First title",
            musicbrainz_recording_id="11111111-1111-4111-8111-111111111111",
            provider_url=source_url,
            source_provider="youtube_music",
        )
        with self.assertRaises(TrackIdentityConflictError):
            self.repository.create_metadata_only_track(
                42,
                "Second title",
                musicbrainz_recording_id="22222222-2222-4222-8222-222222222222",
                provider_url=source_url,
                source_provider="youtube_music",
            )
        with self.repository.engine.connect() as connection:
            source = connection.execute(
                select(TrackSource).where(
                    TrackSource.provider == "youtube",
                    TrackSource.canonical_identifier == "abc123DEF_-",
                )
            ).mappings().one()
        self.assertEqual(source["mapping_status"], "confirmed")
        self.assertEqual(source["track_id"], first_id)

    def test_conflicting_isrc_and_musicbrainz_ids_are_rejected(self) -> None:
        first_id = self.repository.resolve_download_track(
            "https://youtube.com/watch?v=abc123DEF_-",
            title="First recording",
            isrc="USAAA2300001",
            musicbrainz_recording_id="11111111-1111-4111-8111-111111111111",
        )
        with self.assertRaises(TrackIdentityConflictError):
            self.repository.resolve_download_track(
                "https://youtube.com/watch?v=xyz123DEF_-",
                title="Second recording",
                isrc="USAAA2300001",
                musicbrainz_recording_id="22222222-2222-4222-8222-222222222222",
            )
        with self.repository.engine.connect() as connection:
            identifiers = connection.execute(
                select(CatalogTrackIdentifier).where(
                    CatalogTrackIdentifier.track_id == first_id
                )
            ).mappings().all()
        self.assertEqual(
            {(row["namespace"], row["normalized_value"]) for row in identifiers},
            {
                ("isrc", "USAAA2300001"),
                ("musicbrainz_recording", "11111111-1111-4111-8111-111111111111"),
            },
        )

    def test_similar_titles_from_different_sources_are_not_merged(self) -> None:
        first_id = self.repository.resolve_download_track(
            "https://youtube.com/watch?v=abc123DEF_-",
            title="Same title",
            performer="Same artist",
        )
        second_id = self.repository.resolve_download_track(
            "https://youtube.com/watch?v=xyz123DEF_-",
            title="Same title",
            performer="Same artist",
        )

        self.assertNotEqual(first_id, second_id)

    def test_recording_identifiers_pointing_to_different_tracks_raise_conflict(self) -> None:
        isrc_track = self.repository.resolve_download_track(
            "https://youtube.com/watch?v=abc123DEF_-",
            title="Track one",
            isrc="USAAA2300001",
        )
        mbid_track = self.repository.resolve_download_track(
            "https://youtube.com/watch?v=xyz123DEF_-",
            title="Track two",
            musicbrainz_recording_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertNotEqual(isrc_track, mbid_track)

        with self.assertRaises(TrackIdentityConflictError):
            self.repository.resolve_download_track(
                "https://youtube.com/watch?v=another1234",
                title="Conflict",
                isrc="USAAA2300001",
                musicbrainz_recording_id="11111111-1111-4111-8111-111111111111",
            )


if __name__ == "__main__":
    unittest.main()

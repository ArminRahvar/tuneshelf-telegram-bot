import unittest

from app.database.source_identity import (
    ProviderIdentityValidationError,
    canonical_source,
    normalize_isrc,
    normalize_musicbrainz_recording_id,
    provider_asset_identity,
    source_hash,
)


class SourceIdentityTests(unittest.TestCase):
    def test_youtube_hosts_and_url_shapes_share_video_identity(self) -> None:
        urls = (
            "https://music.youtube.com/watch?v=abc123DEF_-&feature=share",
            "https://www.youtube.com/watch?v=abc123DEF_-",
            "https://youtu.be/abc123DEF_-",
            "https://youtube.com/shorts/abc123DEF_-",
        )
        self.assertEqual(
            {canonical_source(url) for url in urls},
            {"youtube:video:abc123DEF_-"},
        )
        self.assertEqual(len({source_hash(url) for url in urls}), 1)

    def test_distinct_youtube_ids_and_meaningful_unknown_queries_stay_distinct(self) -> None:
        first = "https://youtube.com/watch?v=abc123DEF_-"
        second = "https://youtube.com/watch?v=abc123DEF__"
        self.assertNotEqual(canonical_source(first), canonical_source(second))
        self.assertNotEqual(
            canonical_source("https://media.example/audio?token=one"),
            canonical_source("https://media.example/audio?token=two"),
        )

    def test_invalid_source_hash_uses_trimmed_original_text(self) -> None:
        self.assertEqual(
            source_hash("  not a valid URL  "),
            source_hash("not a valid URL"),
        )
        self.assertNotEqual(
            source_hash("not a valid URL"),
            source_hash("not a valid URL/"),
        )

    def test_unknown_ipv6_source_remains_a_valid_deterministic_url(self) -> None:
        source = "https://[2001:db8::1]:8443/audio?token=one"
        canonical = canonical_source(source)
        self.assertEqual(
            canonical,
            "https://[2001:db8::1]:8443/audio?token=one",
        )
        self.assertEqual(source_hash(source), source_hash(canonical))

    def test_recording_identifiers_are_validated_and_normalized(self) -> None:
        self.assertEqual(normalize_isrc("us-rc1-76-07839"), "USRC17607839")
        self.assertIsNone(normalize_isrc("not-an-isrc"))
        self.assertEqual(
            normalize_musicbrainz_recording_id(
                "11111111-1111-4111-8111-111111111111"
            ),
            "11111111-1111-4111-8111-111111111111",
        )
        self.assertIsNone(normalize_musicbrainz_recording_id("not-a-mbid"))

    def test_youtube_provider_identity_requires_matching_url_and_video_id(self) -> None:
        url = "https://music.youtube.com/watch?v=abc123DEF_-"
        self.assertEqual(
            provider_asset_identity(url, "youtube_music", "abc123DEF_-"),
            ("youtube", "video", "abc123DEF_-"),
        )
        with self.assertRaises(ProviderIdentityValidationError):
            provider_asset_identity(url, "youtube_music", "xyz123DEF_-")

    def test_youtube_provider_rejects_non_youtube_urls_and_invalid_ids(self) -> None:
        with self.assertRaises(ProviderIdentityValidationError):
            provider_asset_identity(
                "https://media.example/audio",
                "youtube_music",
                "abc123DEF_-",
            )
        with self.assertRaises(ProviderIdentityValidationError):
            provider_asset_identity(
                "https://youtube.com/watch?v=abc123DEF_-",
                "youtube_music",
                "invalid",
            )
        with self.assertRaises(ProviderIdentityValidationError):
            provider_asset_identity(
                "https://music.youtube.com/watch",
                "youtube_music",
            )

    def test_missing_youtube_context_does_not_infer_identifier(self) -> None:
        self.assertIsNone(
            provider_asset_identity(
                "https://media.example/audio",
                identifier="abc123DEF_-",
            )
        )


if __name__ == "__main__":
    unittest.main()

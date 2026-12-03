"""Canonical identities for download sources and recording-level identifiers."""

import hashlib
import re
from urllib.parse import urlsplit


_YOUTUBE_HOSTS = {
    "music.youtube.com",
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "www.youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_ISRC = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")


class ProviderIdentityValidationError(ValueError):
    """Raised when a provider identifier cannot be verified against its URL."""


def youtube_video_id(url: str) -> str | None:
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or host not in _YOUTUBE_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or (
            port is not None
            and not (
                (scheme == "http" and port == 80)
                or (scheme == "https" and port == 443)
            )
        )
    ):
        return None

    video_id: str | None = None
    if host in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/", maxsplit=1)[0]
    elif parsed.path == "/watch":
        video_id = next(
            (value for key, value in _query_pairs(parsed.query) if key == "v"),
            None,
        )
    else:
        pieces = parsed.path.strip("/").split("/")
        if len(pieces) == 2 and pieces[0] in {"embed", "shorts", "live", "v"}:
            video_id = pieces[1]

    return video_id if video_id and _YOUTUBE_ID.fullmatch(video_id) else None


def _query_pairs(query: str) -> list[tuple[str, str]]:
    from urllib.parse import parse_qsl

    return parse_qsl(query, keep_blank_values=True)


def canonical_source(url: str) -> str:
    value = url.strip()
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError("source_url must be a valid HTTP(S) URL") from error
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not hostname:
        raise ValueError("source_url must be a valid HTTP(S) URL")

    video_id = youtube_video_id(value)
    if video_id is not None:
        return f"youtube:video:{video_id}"

    host = hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = (scheme == "http" and port == 80) or (
        scheme == "https" and port == 443
    )
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.netloc.rsplit("@", maxsplit=1)[0] + "@"
    authority = f"{userinfo}{host}"
    if port is not None and not default_port:
        authority += f":{port}"
    path = parsed.path or "/"
    return f"{scheme}://{authority}{path}" + (
        f"?{parsed.query}" if parsed.query else ""
    )


def source_hash(url: str) -> str:
    value = url.strip()
    try:
        value = canonical_source(value)
    except ValueError:
        pass
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def provider_asset_identity(
    url: str,
    provider: str | None = None,
    identifier: str | None = None,
) -> tuple[str, str, str] | None:
    video_id = youtube_video_id(url)
    normalized_provider = (
        re.sub(r"[^a-z]", "", provider.lower()) if provider else ""
    )
    is_youtube_provider = normalized_provider in {"youtube", "youtubemusic"}

    if video_id is None:
        if is_youtube_provider:
            raise ProviderIdentityValidationError(
                "A YouTube provider source must have a valid YouTube video URL."
            )
        return None

    if identifier is not None:
        if not _YOUTUBE_ID.fullmatch(identifier):
            raise ProviderIdentityValidationError(
                "The supplied YouTube video ID is invalid."
            )
        if identifier != video_id:
            raise ProviderIdentityValidationError(
                "The YouTube URL and supplied video ID do not match."
            )
    return "youtube", "video", video_id


def normalize_isrc(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = re.sub(r"[\s-]", "", value).upper()
    return normalized if _ISRC.fullmatch(normalized) else None


def normalize_musicbrainz_recording_id(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        normalized,
    ):
        return normalized
    return None

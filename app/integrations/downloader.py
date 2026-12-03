"""Interfaces and subprocess adapters for downloading authorized media."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
import shutil
import subprocess


class AudioDownloader(Protocol):
    def download(
        self,
        url: str,
        output_dir: Path,
        progress: Callable[[int], bool | None],
    ) -> Path:
        ...


class AudioProcessor(Protocol):
    def convert(
        self,
        input_path: Path,
        output_path: Path,
        *,
        format: str = "mp3",
    ) -> Path:
        ...


class DownloadCancelledError(Exception):
    pass


@dataclass(frozen=True)
class DownloadedAudio:
    path: Path
    metadata: dict[str, object]


class YtDlpDownloader:
    def download(
        self,
        url: str,
        output_dir: Path,
        progress: Callable[[int], bool | None],
    ) -> Path:
        return self.download_with_metadata(url, output_dir, progress).path

    def download_with_metadata(
        self,
        url: str,
        output_dir: Path,
        progress: Callable[[int], bool | None],
    ) -> DownloadedAudio:
        try:
            import yt_dlp
        except ImportError as exc:
            raise RuntimeError("yt-dlp is not installed") from exc

        output_dir.mkdir(parents=True, exist_ok=True)

        def report_status(update: dict) -> None:
            downloaded = update.get("downloaded_bytes")
            total = update.get("total_bytes") or update.get("total_bytes_estimate")
            if downloaded is not None and total:
                if progress(max(0, min(100, int(downloaded * 100 / total)))) is False:
                    raise DownloadCancelledError("Download was cancelled.")

        options = {
            "format": "bestaudio/best",
            "outtmpl": str(output_dir / "%(title)s [%(id)s].%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [report_status],
        }
        with yt_dlp.YoutubeDL(options) as client:
            result = client.extract_info(url, download=True)
        if not isinstance(result, dict):
            raise RuntimeError("yt-dlp returned no media information")
        requested = (result or {}).get("requested_downloads") or []
        if requested and requested[0].get("filepath"):
            path = Path(requested[0]["filepath"])
        else:
            path = Path(client.prepare_filename(result))
        artist = result.get("artist") or result.get("creator") or result.get("uploader")
        metadata: dict[str, object] = {
            "title": result.get("track") or result.get("title") or path.stem,
            "artist": artist,
            "duration_seconds": result.get("duration"),
            "isrc": result.get("isrc"),
            "musicbrainz_recording_id": (
                result.get("musicbrainz_trackid")
                or result.get("musicbrainz_recordingid")
            ),
            "source_id": result.get("id"),
            "source_provider": result.get("extractor_key"),
        }
        return DownloadedAudio(path, metadata)


class FFmpegProcessor:
    def convert(
        self,
        input_path: Path,
        output_path: Path,
        *,
        format: str = "mp3",
    ) -> Path:
        executable = shutil.which("ffmpeg")
        if executable is None:
            raise RuntimeError("FFmpeg is not installed")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                executable,
                "-y",
                "-v",
                "error",
                "-i",
                str(input_path),
                "-vn",
                "-codec:a",
                "libmp3lame" if format.lower() == "mp3" else "aac",
                str(output_path),
            ],
            check=True,
            capture_output=True,
        )
        return output_path

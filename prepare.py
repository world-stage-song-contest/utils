#!/usr/bin/env python3
# pyright: reportMissingImports=false

import argparse
import json
import os
import re
import shlex
import subprocess as sp
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Union

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import app_cache
import app_config
import common
import country_schemes
import ffmpeg_tools
import song_api

base_url = 'https://media.world-stage.org'
OUT_HANDLE = sys.stdout
ERR_HANDLE = sys.stderr


@dataclass(frozen=True)
class S3Config:
    endpoint_url: str
    bucket: str
    profile: str


@dataclass(frozen=True)
class UploadSession:
    """A configured S3 target and, unless dry-running, its initialized client."""

    config: S3Config
    client: Any | None


class S3NotConfigured(RuntimeError):
    """Raised when optional S3 settings have not been supplied."""


@dataclass(frozen=True)
class PrepareRequest:
    """The GUI- and CLI-independent description of one preparation job."""

    mode: str
    media_file: Path
    image_type: str | None
    artist: str
    title: str
    language: str
    output_directory: Path | None
    upload: bool
    subtitles: bool
    overwrite_existing: bool
    ffmpeg: str
    ffprobe: str
    clear_upload_cache: bool = False
    dry_run_mode: bool = False
    quiet_mode: bool = False
    subtitles_file: Path | None = None
    update_song_links: bool = False
    song_id: int | None = None


def save_s3_config(config: S3Config) -> Path:
    return app_config.update_s3_settings(config.__dict__)


def load_s3_config() -> S3Config:
    data = app_config.s3_settings()
    if data is None:
        raise S3NotConfigured(
            f"S3 configuration not found at {app_config.config_path()}. "
            "Run 'prepare.py configure-s3 --endpoint-url URL' first."
        )
    config = S3Config(data["endpoint_url"], data["bucket"], data["profile"])
    if not all((config.endpoint_url, config.bucket, config.profile)):
        raise RuntimeError(f"Invalid S3 configuration in {app_config.config_path()}: values must not be empty")
    return config


def s3_configured() -> bool:
    """Return whether uploads can be used without raising an error."""
    try:
        load_s3_config()
    except S3NotConfigured:
        return False
    return True


@dataclass
class SongData:
    audio_path: Path
    output_directory: Path | None
    image_type: str | None
    artist: str
    title: str
    language: str
    subtitles: bool
    subtitles_file: Path | None = None

    def __post_init__(self):
        if not re.fullmatch(r"[a-z]{3}", self.language):
            raise ValueError(f"invalid ISO 639-3 language code: {self.language!r}")

        if not self.audio_path.exists():
            raise FileNotFoundError(self.audio_path)
        if (p := self.image_path()) is not None and not p.exists():
            raise FileNotFoundError(self.image_path())
        if (p := self.subtitles_path()) is not None:
            if p.suffix.lower() != ".vtt":
                raise ValueError("Subtitles must be a WebVTT (.vtt) file")
            if not p.is_file():
                raise FileNotFoundError(p)

        # Years: wsYYYYcc.* or wsYYYYcc-<entry code>.*
        # Specials: ws<4-digit special ID><entry code>.*, such as ws0005sha.mov for special -5
        name = self.audio_path.name.lower()
        self._year_label: str | None = None
        if m := re.fullmatch(r"ws(\d{4})([a-z]{2})(?:-([a-z0-9][a-z0-9-]*))?\.[^.]+", name):
            self._year, self._cc, self._entry_code = m[1], m[2], m[3]
        elif (m := re.fullmatch(r"ws(\d{4})([a-z][a-z0-9]{2,})\.[^.]+", name)) and int(m[1]) > 0:
            # The country is not in the name. use_api_song() fills it in.
            self._year, self._cc, self._entry_code = f"-{int(m[1])}", None, m[2]
        else:
            raise ValueError(
                f"invalid filename {self.audio_path.name!r}, expected wsYYYYcc, wsYYYYcc-code "
                "or ws<special ID><entry code>",
            )

    def output_path(self) -> Path:
        ext = '.mov' if self.image_type is None else '.m4a'

        if self.output_directory is not None:
            return self.output_directory / f"{self.audio_path.stem}{ext}"
        else:
            return self.audio_path.with_suffix(ext)

    def image_path(self) -> Path | None:
        if self.image_type is not None:
            return self.audio_path.with_suffix(self.image_type)

        return None

    def subtitles_path(self) -> Path | None:
        if not self.subtitles:
            return None

        return self.subtitles_file or self.audio_path.with_suffix('.vtt')

    def base_name(self) -> str:
        return self.audio_path.stem

    def json_path(self) -> Path:
        return self.output_path().with_suffix('.json')

    def image_name(self) -> str:
        ip = self.image_path()
        if not ip:
            return ''

        return ip.name

    def subtitles_name(self) -> str:
        sp = self.subtitles_path()
        if not sp:
            return ''

        return f"{self.base_name()}.vtt"

    def year_cc(self) -> tuple[str, str | None]:
        return self._year, self._cc

    def entry_code(self) -> str | None:
        return self._entry_code

    def is_special(self) -> bool:
        return common.is_special_year(self._year)

    def use_api_song(self, song: dict) -> None:
        """Take the country of a special from its API song, and its full name from the API."""
        if not song_api.year_matches(song, self._year):
            raise ValueError(f"Song {song.get('id')} is not in special {self._year}")
        api_code = str(song.get("entry_code") or "").strip().lower() or None
        if api_code is not None and api_code != self._entry_code:
            raise ValueError(f"Song {song.get('id')} has entry code {api_code}, not {self._entry_code}")
        self._cc = str(song.get("country_id") or "").strip().lower()
        self._entry_code = api_code
        self._year_label = song_api.year_label(self._year)

    def formatted_artist(self) -> str:
        return formatted_artist(self.artist)

    def media_tags(self) -> ffmpeg_tools.MediaTags:
        if self._cc is None:
            raise ValueError(f"The country of {self.base_name()} is not known")
        return media_tags(self._year_label or self._year, self._cc, self.artist, self.title, self.language)


def tag_date(year: str) -> str:
    """Specials have no year number, so they get no date tag."""
    return "" if common.is_special_year(year) else year


def media_tags(
    year: str, cc: str, artist: str, title: str, language: str, country: str | None = None,
) -> ffmpeg_tools.MediaTags:
    """Build the standard World Stage metadata for a country performance."""
    scheme = country_schemes.schemes.get(cc.upper())
    if scheme is not None:
        country_name = scheme.name
    elif country:
        country_name = country
    else:
        raise ValueError(f"unknown country code '{cc}'")
    return ffmpeg_tools.MediaTags(
        title=title,
        artist=artist,
        album=f"{country_name} {year}",
        keywords=f"{country_name};{year}",
        date=tag_date(year),
        location=country_name,
        language=language,
    )

quiet = ContextVar("quiet", default=False)
dry_run = ContextVar("dry_run", default=False)
overwrite = ContextVar("overwrite", default=False)

def cmd_str(cmd: list[str]) -> str:
    return shlex.join(cmd) if os.name != 'nt' else sp.list2cmdline(cmd)

def qprint(*args: object) -> None:
    if not quiet.get():
        print(*args, file=ERR_HANDLE)

Std = Union[int, None, IO[bytes]]

def run(cmd: list[str], capture: bool = False) -> sp.CompletedProcess:
    qprint("$", cmd_str(cmd))
    if dry_run.get():
        return sp.CompletedProcess(cmd, 0, b"", b"")

    stdout: Std
    stderr: Std

    if quiet.get():
        stdout = sp.PIPE if capture else sp.DEVNULL
        stderr = sp.PIPE if capture else sp.DEVNULL
    else:
        stdout = sp.PIPE if capture else None
        stderr = sp.PIPE if capture else None

    try:
        return sp.run(cmd, check=True, stdout=stdout, stderr=stderr)
    except sp.CalledProcessError as e:
        out = (e.stdout or b"").decode("utf-8", "replace")
        err = (e.stderr or b"").decode("utf-8", "replace")
        message = f"command failed: {cmd}\nstdout:\n{out}\nstderr:\n{err}"
        print(message, file=ERR_HANDLE)
        raise RuntimeError(message) from e

def setup_args() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare files for the CDN.")

    parser.add_argument("--dry-run", "-n", action="store_true", help="Only output the commands that will be run")
    parser.add_argument("--quiet", "-q", action="store_true", help="Do not print commands that are executed")
    parser.add_argument("--overwrite", "-y", action="store_true", help="Overwrite files without asking")
    parser.add_argument("--output-directory", "-o", type=Path, help="Output destination")
    parser.add_argument("--upload", "-u", dest="upload", action="store_true", help="Upload the files (default)")
    parser.add_argument("--no-upload", "-U", dest="upload", action="store_false", help="Do not upload the files")
    parser.add_argument("--subtitles", "-s", action="store_true", help="Add a subtitle track. Must be in the same directory as the video file and have a .vtt extension")
    parser.add_argument("--subtitles-file", type=Path, help="Include and upload this WebVTT file instead of the matching .vtt sidecar")
    parser.add_argument("--update-song-links", "-l", action="store_true", help="Update World Stage links after uploading; find the song from the filename's year, country and entry code")
    parser.add_argument("--song-id", type=int, help="Optional song ID override instead of automatic filename lookup")
    parser.add_argument("--clear-upload-cache", action="store_true", help="Forget cached upload records before processing")

    subparsers = parser.add_subparsers(dest="mode", required=True)

    audio = subparsers.add_parser("audio", help="Process an audio file with an associated image")
    audio.add_argument("media_file", type=Path, help="Audio file in the format wsYEARcc.TYPE")
    audio.add_argument("image_type", type=str, help="Image format (jpg, png, webp, etc.)")
    audio.add_argument("artist", type=str, help="The name of the song's artist")
    audio.add_argument("title", type=str, help="The title of the song")
    audio.add_argument("language", type=str, help="ISO 639-3 language code of the song")

    video = subparsers.add_parser("video", help="Process a video file and only generate JSON")
    video.add_argument("media_file", type=Path, help="Video file in the format wsYEARcc.TYPE")
    video.add_argument("artist", type=str, help="The name of the song's artist")
    video.add_argument("title", type=str, help="The title of the song")
    video.add_argument("language", type=str, help="ISO 639-3 language code of the song")

    configure_s3 = subparsers.add_parser("configure-s3", help="Save S3 upload settings for future runs")
    configure_s3.add_argument("--endpoint-url", required=True, help="S3-compatible endpoint URL")
    configure_s3.add_argument("--bucket", default="", help="Bucket name")
    configure_s3.add_argument("--profile", default="", help="AWS profile name")

    parser.set_defaults(upload=s3_configured())

    return parser

def confirm_overwrite(path: Path) -> bool:
    if overwrite.get():
        return True
    if not path.exists():
        return True
    inp = input(f"File {path} already exists. Overwrite? [y/N]") or 'n'
    return inp.lower().startswith('y')

def formatted_artist(artist: str) -> str:
    """Format the semicolon-separated artist value used in CDN metadata."""
    parts = artist.split(";")
    if len(parts) == 1:
        return artist
    if len(parts) == 2:
        return " & ".join(parts)
    return ", ".join(parts[:-1]) + " & " + parts[-1]


def write_json(
    *,
    json_path: Path,
    base_name: str,
    artist: str,
    title: str,
    duration: int,
    mode: str,
    image_name: str = "",
    subtitles_name: str = "",
    overwrite_existing: bool | None = None,
    display_title: str | None = None,
) -> Path:
    """Write the canonical CDN JSON document for one prepared media file.

    ``None`` retains prepare.py's interactive overwrite behaviour.  Batch jobs
    pass an explicit value so their worker processes never require input.
    """

    if not quiet.get():
        print(f"Creating the json file at {json_path}", file=OUT_HANDLE)

    if dry_run.get():
        return json_path

    if overwrite_existing is None and not confirm_overwrite(json_path):
        return json_path
    if overwrite_existing is False and json_path.exists():
        return json_path

    if mode == 'video':
        ext = 'mov'
        ct = 'video/mp4'
    elif mode == 'audio':
        ext = 'm4a'
        ct = 'audio/mp4'
    else:
        raise ValueError(f"Unknown mode: {mode}")

    data = {
        "title": display_title if display_title is not None else f"{formatted_artist(artist)} – {title}",
        "duration": duration,
        "sources": [
            {
                "url": f"{base_url}/{base_name}.{ext}",
                "contentType": ct,
                "quality": 1080
            }
        ]
    }

    if mode == 'audio':
        data['thumbnail'] = f"{base_url}/{image_name}"

    if subtitles_name:
        data['textTracks'] = [{
            "default": True,
            "name": "Subtitles",
            "contentType": "text/vtt",
            "url": f"{base_url}/{subtitles_name}"
        }]

    with json_path.open('w') as f:
        json.dump(data, f, ensure_ascii=True, indent=4)

    return json_path


def make_json(song: SongData, duration: int, mode: str) -> Path:
    """Create metadata for a prepare.py request using the canonical schema."""
    return write_json(
        json_path=song.json_path(), base_name=song.base_name(), artist=song.artist,
        title=song.title, duration=duration, mode=mode, image_name=song.image_name(),
        subtitles_name=song.subtitles_name() if song.subtitles else "",
    )


def make_json_for_media(
    media_path: Path,
    *,
    artist: str,
    title: str,
    duration: int,
    mode: str,
    image_path: Path | None = None,
    overwrite_existing: bool,
) -> Path:
    """Create preparation-compatible JSON without requiring a ``SongData`` input.

    Batch metadata accepts historical language values that ``SongData`` rightly
    rejects for manual preparation, so this small adapter takes the already
    prepared file and its display metadata directly.
    """
    if mode == "audio" and image_path is None:
        raise ValueError("Audio metadata requires a cover image")
    return write_json(
        json_path=media_path.with_suffix(".json"), base_name=media_path.stem,
        artist=artist, title=title, duration=duration, mode=mode,
        image_name=image_path.name if image_path is not None else "",
        overwrite_existing=overwrite_existing,
    )

def create_s3_client(config: S3Config):
    """Create an S3-compatible client using the configured AWS profile."""
    try:
        session = boto3.Session(profile_name=config.profile)
        return session.client("s3", endpoint_url=config.endpoint_url)
    except BotoCoreError as exc:
        message = f"Could not initialize S3 profile {config.profile!r}: {exc}"
        print(message, file=ERR_HANDLE)
        raise RuntimeError(message) from exc


def open_upload_session(enabled: bool, *, dry_run_mode: bool = False) -> UploadSession | None:
    """Open the shared cached S3 upload session used by every workflow.

    Configuration errors remain visible to the caller so each command can
    decide whether optional uploads should be skipped or should stop the run.
    """
    if not enabled:
        return None
    config = load_s3_config()
    if dry_run_mode:
        return UploadSession(config, None)
    app_cache.initialize_database()
    return UploadSession(config, create_s3_client(config))


def remote_object_matches(client, bucket: str, object_name: str, size: int) -> bool:
    """Confirm a cached upload still exists in the bucket with the expected size."""
    if client is None:
        return False
    try:
        head = client.head_object(Bucket=bucket, Key=object_name)
    except (BotoCoreError, ClientError):
        return False
    return head.get("ContentLength") == size


def upload(path: Path | None, config: S3Config, client, object_name: str | None = None) -> None:
    if path is None:
        return
    object_name = object_name or path.name

    if (
        not dry_run.get()
        and app_cache.is_cached_upload(path, config.endpoint_url, config.bucket, object_name)
        and remote_object_matches(client, config.bucket, object_name, path.stat().st_size)
    ):
        print(f"Skipping unchanged upload: {path}", file=OUT_HANDLE)
        return

    suffix = path.suffix.lower()
    extra_args: dict[str, str] = {}
    if suffix == '.mov':
        extra_args['ContentType'] = 'video/mp4'
    elif suffix == '.m4a':
        extra_args['ContentType'] = 'audio/mp4'
    elif suffix in {'.jpg', '.jpeg'}:
        extra_args['ContentType'] = 'image/jpeg'
    elif suffix == '.png':
        extra_args['ContentType'] = 'image/png'
    elif suffix == '.webp':
        extra_args['ContentType'] = 'image/webp'
    elif suffix == '.json':
        extra_args['ContentType'] = 'application/json'
    elif suffix == '.vtt':
        extra_args['ContentType'] = 'text/vtt'

    print(f"Uploading {path} to s3://{config.bucket}/{object_name}", file=OUT_HANDLE)
    if dry_run.get():
        return
    if client is None:
        raise RuntimeError("S3 client was not initialized")
    try:
        if extra_args:
            client.upload_file(str(path), config.bucket, object_name, ExtraArgs=extra_args)
        else:
            client.upload_file(str(path), config.bucket, object_name)
    except (BotoCoreError, ClientError, OSError) as exc:
        message = f"Could not upload {path} to s3://{config.bucket}/{object_name}: {exc}"
        print(message, file=ERR_HANDLE)
        raise RuntimeError(message) from exc
    app_cache.store_upload(path, config.endpoint_url, config.bucket, object_name)

def execute(request: PrepareRequest) -> None:
    """Prepare one audio or video item, optionally uploading its artifacts."""
    if request.mode not in {"audio", "video"}:
        raise ValueError(f"Unknown mode: {request.mode}")

    quiet.set(request.quiet_mode)
    dry_run.set(request.dry_run_mode)
    overwrite.set(request.overwrite_existing)

    song_token = ""
    if request.update_song_links:
        if not request.upload or not s3_configured():
            raise RuntimeError("World Stage link updates require configured S3 uploads")
        song_token = str(app_config.recap_settings()["song_api_token"]).strip()
        if not song_token:
            raise ValueError("Configure a World Stage song API token before updating media links")
        if request.song_id is not None and request.song_id <= 0:
            raise ValueError("World Stage song ID must be positive")

    img_type = f'.{request.image_type.lstrip(".")}' if request.mode == "audio" and request.image_type else None
    if request.mode == "audio" and img_type is None:
        raise ValueError("Audio preparation requires an image type, such as jpg or png")

    song = SongData(audio_path=request.media_file,
                    image_type=img_type,
                    output_directory=request.output_directory,
                    artist=request.artist,
                    title=request.title,
                    language=request.language.lower(),
                    subtitles=request.subtitles or request.subtitles_file is not None,
                    subtitles_file=request.subtitles_file)

    song_id = request.song_id
    if song.is_special():
        # The tags need the country, which only the API knows for a special.
        token = song_token or str(app_config.recap_settings()["song_api_token"]).strip()
        year, _ = song.year_cc()
        api_song = (song_api.get_song(token, song_id) if song_id is not None
                    else song_api.find_song(token, year=year, entry_code=song.entry_code()))
        song.use_api_song(api_song)
        song_id = api_song["id"]
        print(f"Found World Stage song {song_id} for {song.base_name()}", file=OUT_HANDLE)
    elif request.update_song_links and song_id is None:
        if request.dry_run_mode:
            qprint(f"Would find the World Stage song ID from {song.base_name()}")
        else:
            year, cc = song.year_cc()
            song_id = song_api.find_song_id(song_token, year=year, country=cc, entry_code=song.entry_code())
            print(f"Found World Stage song {song_id} for {song.base_name()}", file=OUT_HANDLE)

    if request.clear_upload_cache:
        if request.dry_run_mode:
            qprint(f"Would clear upload records in {app_cache.database_path()}")
        else:
            app_cache.initialize_database()
            app_cache.clear_upload_cache()
            print(f"Cleared upload cache records in {app_cache.database_path()}", file=ERR_HANDLE)

    try:
        upload_session = open_upload_session(request.upload, dry_run_mode=request.dry_run_mode)
    except S3NotConfigured:
        qprint("S3 is not configured; continuing without uploads.")
        upload_session = None

    song.output_path().parent.mkdir(parents=True, exist_ok=True)

    media = ffmpeg_tools.FFmpeg(request.ffmpeg, request.ffprobe, run)
    media_path = song.output_path()
    if confirm_overwrite(media_path):
        if request.mode == "audio":
            cover = song.image_path()
            assert cover is not None
            media.make_audio(cover, song.audio_path, media_path, song.media_tags())
        else:
            media.make_video(song.audio_path, song.subtitles_path(), media_path, song.media_tags())
    duration = 0 if dry_run.get() else media.duration(media_path)
    json_path = make_json(song, duration, request.mode)

    if upload_session is not None:
        upload(media_path, upload_session.config, upload_session.client)
        upload(json_path, upload_session.config, upload_session.client)
        upload(song.image_path(), upload_session.config, upload_session.client)
        upload(song.subtitles_path(), upload_session.config, upload_session.client,
               object_name=song.subtitles_name() or None)
        if request.update_song_links:
            if request.dry_run_mode:
                qprint(f"Would update World Stage media links for {song.base_name()}, preserving its original link")
            else:
                year, cc = song.year_cc()
                song_api.update_song_links(
                    song_token, song_id=song_id, year=year, country=cc,
                    entry_code=song.entry_code(), video_link=song_api.media_url(media_path.name),
                    poster_link=song_api.media_url(song.image_name()) if song.image_path() else None,
                    vtt_link=song_api.media_url(song.subtitles_name()) if song.subtitles else None,
                )
                print(f"Updated World Stage media links for song {song_id}", file=OUT_HANDLE)


def main() -> None:
    args = setup_args().parse_args()

    if args.mode == "configure-s3":
        path = save_s3_config(S3Config(args.endpoint_url, args.bucket, args.profile))
        print(f"Saved S3 configuration to {path}", file=OUT_HANDLE)
        return

    settings = app_config.recap_settings()
    request = PrepareRequest(
        mode=args.mode,
        media_file=args.media_file,
        image_type=args.image_type if args.mode == "audio" else None,
        artist=args.artist,
        title=args.title,
        language=args.language,
        output_directory=args.output_directory,
        upload=args.upload,
        subtitles=args.subtitles,
        overwrite_existing=args.overwrite,
        ffmpeg=str(settings["ffmpeg"]),
        ffprobe=str(settings["ffprobe"]),
        clear_upload_cache=args.clear_upload_cache,
        dry_run_mode=args.dry_run,
        quiet_mode=args.quiet,
        subtitles_file=args.subtitles_file,
        update_song_links=args.update_song_links,
        song_id=args.song_id,
    )
    try:
        execute(request)
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=ERR_HANDLE)
        raise

if __name__ == '__main__':
    main()

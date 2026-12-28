from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone

from .models import Track

log = logging.getLogger("jellyfiesta.store")

AUDIO_EXTENSIONS = {".flac", ".mp3", ".m4a", ".opus", ".wav", ".ogg", ".aac", ".webm"}


def safe_component(value: str | None, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._() -]+", "_", (value or "").strip())
    cleaned = cleaned.strip(" .")
    return (cleaned[:120] or fallback)


class CatalogStore:
    """Persistent mapping from provider track keys to files in the inbox."""

    def __init__(self, inbox: Path, state: Path):
        self.inbox = inbox
        self.state = state
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        self._file = self.state / "catalog.json"
        self._lock = threading.Lock()
        self._tracks: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._file.exists():
            return
        try:
            payload = json.loads(self._file.read_text())
            self._tracks = payload.get("tracks", {}) if isinstance(payload, dict) else {}
        except (OSError, ValueError) as ex:
            log.warning("catalog load failed: %s", type(ex).__name__)
            self._tracks = {}

    def _save(self) -> None:
        tmp = self._file.with_suffix(".json.tmp")
        with self._lock:
            tmp.write_text(json.dumps({"tracks": self._tracks}, indent=2))
            os.replace(tmp, self._file)

    def lookup(self, track: Track) -> Path | None:
        entry = self._tracks.get(track.key)
        if not isinstance(entry, dict):
            return None
        rel = entry.get("path")
        if not isinstance(rel, str):
            return None
        path = (self.inbox / rel).resolve()
        try:
            path.relative_to(self.inbox.resolve())
        except ValueError:
            return None
        return path if path.is_file() else None

    def destination(self, track: Track, extension: str) -> Path:
        ext = extension if extension.startswith(".") else "." + extension
        artist = safe_component(track.artist, "Unknown Artist")
        album = safe_component(track.album, "Singles")
        title = safe_component(track.title, "Unknown Track")
        prefix = f"{track.track_number:02d} - " if track.track_number else ""
        filename = f"{prefix}{title}{ext.lower()}"
        return self.inbox / artist / album / filename

    def record(self, track: Track, path: Path) -> None:
        rel = path.resolve().relative_to(self.inbox.resolve()).as_posix()
        self._tracks[track.key] = {
            "path": rel,
            "artist": track.artist,
            "title": track.title,
            "album": track.album,
            "deezer_id": track.deezer_id,
            "album_id": track.album_id,
            "deezer_track_id": track.deezer_id,
            "deezer_album_id": track.album_id,
            "acquired_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save()

    def remove(self, track_key: str) -> None:
        if self._tracks.pop(track_key, None) is not None:
            self._save()

    def snapshot(self) -> dict[str, dict]:
        return dict(self._tracks)


class ValidationError(ValueError):
    pass


def validate_audio_file(path: Path, track: Track, expected_size: int | None = None) -> None:
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError as ex:
        raise ValidationError("audio file is missing") from ex
    if size <= 0:
        raise ValidationError("audio file is empty")
    if expected_size is not None and size != expected_size:
        raise ValidationError(f"audio size {size} does not match expected {expected_size}")
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as ex:
        raise ValidationError(f"ffprobe failed: {type(ex).__name__}") from ex
    if result.returncode != 0:
        raise ValidationError("ffprobe rejected the audio file")
    try:
        duration = float(result.stdout.strip())
    except ValueError as ex:
        raise ValidationError("ffprobe returned no duration") from ex
    if not math.isfinite(duration) or duration <= 0:
        raise ValidationError("audio duration is not positive")
    if track.duration:
        tolerance = max(10.0, track.duration * 0.1)
        if abs(duration - track.duration) > tolerance:
            raise ValidationError(
                f"audio duration {duration:.1f}s does not match expected {track.duration}s"
            )


def publish_file_atomically(source: Path, destination: Path, inbox: Path) -> None:
    source = Path(source)
    destination = Path(destination)
    stage_dir = Path(inbox) / ".jellyfiesta-staging"
    stage_dir.mkdir(parents=True, exist_ok=True)
    stage = stage_dir / f"{uuid.uuid4().hex}{destination.suffix}.part"
    try:
        with source.open("rb") as src, stage.open("wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, destination)
        try:
            dir_fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        stage.unlink(missing_ok=True)
        raise


def _track_entry() -> dict:
    return {
        "status": "pending",
        "path": None,
        "local": False,
        "attempts": 0,
        "next_retry_at": 0,
        "error": None,
    }


class AlbumManifestStore:
    """Persistent per-album track completion ledger."""

    def __init__(self, state: Path, retry_base: float = 5.0):
        self.state = Path(state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.retry_base = max(0.0, retry_base)
        self._file = self.state / "albums.json"
        self._lock = threading.Lock()
        self._albums: dict[int, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._file.exists():
            return
        try:
            payload = json.loads(self._file.read_text())
            raw = payload.get("albums", {}) if isinstance(payload, dict) else {}
            albums: dict[int, dict] = {}
            for key, value in raw.items():
                if not isinstance(value, dict):
                    continue
                album_id = int(value.get("album_id", key))
                tracks = value.get("tracks") if isinstance(value.get("tracks"), dict) else {}
                normalized = {}
                for track_key, entry in tracks.items():
                    base = _track_entry()
                    if isinstance(entry, dict):
                        base.update({k: entry[k] for k in base if k in entry})
                    normalized[str(track_key)] = base
                albums[album_id] = {
                    "album_id": album_id,
                    "status": value.get("status", "pending"),
                    "tracks": normalized,
                    "updated_at": value.get("updated_at", 0),
                }
            self._albums = albums
        except (OSError, ValueError) as ex:
            log.warning("album manifest load failed: %s", type(ex).__name__)
            self._albums = {}

    def save(self) -> None:
        tmp = self._file.with_suffix(".json.tmp")
        payload = {"albums": {str(k): v for k, v in self._albums.items()}}
        with self._lock:
            tmp.write_text(json.dumps(payload, indent=2))
            os.replace(tmp, self._file)

    def get(self, album_id: int) -> dict | None:
        return self._albums.get(int(album_id))

    def snapshot(self) -> dict[int, dict]:
        return dict(self._albums)

    def ensure(self, album_id: int, tracks: list[Track]) -> dict:
        album_id = int(album_id)
        existing = self._albums.get(album_id)
        if existing is None:
            existing = {
                "album_id": album_id,
                "status": "pending",
                "tracks": {},
                "updated_at": 0,
            }
        old_tracks = existing.get("tracks") or {}
        new_tracks: dict[str, dict] = {}
        for track in tracks:
            old = old_tracks.get(track.key)
            if isinstance(old, dict) and old.get("status") == "done":
                raw_path = old.get("path")
                path_ok = bool(raw_path) and Path(raw_path).is_file()
                if old.get("local") or path_ok:
                    entry = _track_entry()
                    entry.update({k: old[k] for k in entry if k in old})
                    new_tracks[track.key] = entry
                    continue
                new_tracks[track.key] = _track_entry()
                continue
            entry = _track_entry()
            if isinstance(old, dict):
                entry.update({k: old[k] for k in entry if k in old})
            new_tracks[track.key] = entry
        existing["tracks"] = new_tracks
        existing["updated_at"] = int(time.time())
        self._albums[album_id] = existing
        self.save()
        return existing

    def mark_running(self, album_id: int) -> None:
        album = self._albums.get(int(album_id))
        if album is None:
            return
        album["status"] = "running"
        album["updated_at"] = int(time.time())
        self.save()

    def mark_track(
        self,
        album_id: int,
        track_key: str,
        status: str,
        *,
        path: Path | None = None,
        local: bool = False,
        error: str | None = None,
    ) -> None:
        album = self._albums.get(int(album_id))
        if album is None:
            return
        entry = album["tracks"].setdefault(track_key, _track_entry())
        entry["status"] = status
        entry["path"] = str(path) if path is not None else None
        entry["local"] = bool(local)
        entry["error"] = None if status == "done" else error
        if status == "done":
            entry["next_retry_at"] = 0
        album["updated_at"] = int(time.time())
        self.save()

    def mark_failed_attempt(
        self,
        album_id: int,
        track_key: str,
        error: str,
        now: float,
        max_backoff: float = 300.0,
    ) -> None:
        album = self._albums.get(int(album_id))
        if album is None:
            return
        entry = album["tracks"].setdefault(track_key, _track_entry())
        attempts = int(entry.get("attempts", 0)) + 1
        entry["attempts"] = attempts
        entry["status"] = "failed"
        entry["error"] = str(error)
        entry["next_retry_at"] = int(now + min(max_backoff, self.retry_base * (2 ** (attempts - 1))))
        album["updated_at"] = int(time.time())
        self.save()

    def reset_failed(self, album_id: int) -> None:
        album = self._albums.get(int(album_id))
        if album is None:
            return
        for entry in album["tracks"].values():
            if entry.get("status") == "failed":
                entry["status"] = "pending"
                entry["attempts"] = 0
                entry["next_retry_at"] = 0
                entry["error"] = None
        album["updated_at"] = int(time.time())
        self.save()

    def set_status(self, album_id: int, status: str) -> None:
        album = self._albums.get(int(album_id))
        if album is None:
            return
        album["status"] = status
        album["updated_at"] = int(time.time())
        self.save()


def tag_audio(path: Path, track: Track) -> None:
    """Best-effort metadata enrichment; acquisition still works if mutagen fails."""
    if not (track.title or track.artist or track.album):
        return
    try:
        from mutagen import File as MutagenFile
    except ImportError:
        return
    try:
        audio = MutagenFile(path, easy=True)
        if audio is None:
            return
        values = {
            "title": track.title,
            "artist": track.artist,
            "album": track.album,
            "albumartist": track.artist,
            "tracknumber": str(track.track_number) if track.track_number else "",
            "date": str(track.year) if track.year else "",
        }
        for key, value in values.items():
            if value:
                audio[key] = [value]
        audio.save()
    except Exception as ex:
        log.info("tagging skipped for %s: %s", path.name, type(ex).__name__)

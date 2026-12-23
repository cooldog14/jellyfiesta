from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import threading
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

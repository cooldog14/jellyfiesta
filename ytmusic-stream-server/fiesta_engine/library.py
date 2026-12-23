from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any

import httpx

from .models import Track, normalize

log = logging.getLogger("jellyfiesta.library")


@dataclass(frozen=True)
class LocalHit:
    found: bool
    path: Path | None = None


class JellyfinLibrary:
    """Resolve owned audio through Jellyfin's native library API."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        music_root: str | None = None,
        remote_music_root: str = "/data/media/music",
        timeout: float = 10.0,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.music_root = Path(music_root) if music_root else None
        self.remote_music_root = remote_music_root.rstrip("/")
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _local_path(self, remote: str | None) -> Path | None:
        if not remote:
            return None
        path = Path(remote)
        if self.music_root and remote.startswith(self.remote_music_root):
            suffix = remote[len(self.remote_music_root):].lstrip("/")
            path = self.music_root / suffix
        return path if path.exists() else None

    async def find(self, track: Track) -> LocalHit:
        if not self.configured or not (track.title or track.artist):
            return LocalHit(False)
        term = " ".join(x for x in (track.artist, track.title) if x).strip()
        headers = {
            "Authorization": (
                'MediaBrowser Client="JellyFiesta", Device="engine", '
                'DeviceId="jellyfiesta-engine", Version="2", '
                f'Token="{self.api_key}"'
            )
        }
        params = {
            "Recursive": "true",
            "IncludeItemTypes": "Audio",
            "SearchTerm": term,
            "Fields": "Path,ProviderIds",
            "Limit": "25",
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(self.base_url + "/Items", params=params, headers=headers)
                response.raise_for_status()
                items = response.json().get("Items", [])
        except (httpx.HTTPError, ValueError) as ex:
            log.info("Jellyfin local lookup unavailable: %s", type(ex).__name__)
            return LocalHit(False)

        expected_title = normalize(track.title)
        expected_artist = normalize(track.artist)
        for item in items:
            if normalize(item.get("Name")) != expected_title:
                continue
            if expected_artist:
                artists = " ".join(str(a) for a in (item.get("Artists") or []))
                album_artist = str(item.get("AlbumArtist") or "")
                if expected_artist not in normalize(artists + " " + album_artist):
                    continue
            return LocalHit(True, self._local_path(item.get("Path")))
        return LocalHit(False)

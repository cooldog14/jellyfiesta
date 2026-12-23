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
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.music_root = Path(music_root) if music_root else None
        self.remote_music_root = remote_music_root.rstrip("/")
        self.timeout = timeout
        self.transport = transport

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
        return path if path.is_file() else None

    async def find(self, track: Track) -> LocalHit:
        if not self.configured or not track.title:
            return LocalHit(False)
        # Title-only search finds owned files; search injection can return
        # pathless online matches that must not look like owned recordings.
        params_search = {
            "Recursive": "true",
            "IncludeItemTypes": "Audio",
            "SearchTerm": track.title,
            "Fields": "Path,ProviderIds",
            "Limit": "100",
        }
        headers = {
            "Authorization": (
                'MediaBrowser Client="JellyFiesta", Device="engine", '
                'DeviceId="jellyfiesta-engine", Version="2", '
                f'Token="{self.api_key}"'
            )
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                response = await client.get(self.base_url + "/Items", params=params_search, headers=headers)
                response.raise_for_status()
                items = response.json().get("Items", [])
        except (httpx.HTTPError, ValueError) as ex:
            log.info("Jellyfin local lookup unavailable: %s", type(ex).__name__)
            return LocalHit(False)

        expected_title = normalize(track.title)
        expected_artist = normalize(track.artist)
        unmapped = False
        for item in items:
            if normalize(item.get("Name")) != expected_title:
                continue
            if expected_artist:
                artists = " ".join(str(a) for a in (item.get("Artists") or []))
                album_artist = str(item.get("AlbumArtist") or "")
                if expected_artist not in normalize(artists + " " + album_artist):
                    continue
            remote = item.get("Path")
            if not remote:
                continue
            local = self._local_path(remote)
            if local:
                return LocalHit(True, local)
            unmapped = True
        return LocalHit(True, None) if unmapped else LocalHit(False)

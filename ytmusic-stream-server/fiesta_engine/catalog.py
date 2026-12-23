from __future__ import annotations

import logging
from typing import Any

import httpx

from .models import Track

log = logging.getLogger("jellyfiesta.catalog")


class DeezerCatalog:
    """Read-only metadata client. It does not obtain protected audio streams."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = (base_url or "https://api.deezer.com").rstrip("/")
        self.timeout = timeout
        self.transport = transport

    async def _get(self, path: str) -> dict[str, Any] | None:
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                response = await client.get(self.base_url + path)
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or payload.get("error"):
                    return None
                return payload
        except (httpx.HTTPError, ValueError) as ex:
            log.info("Deezer metadata unavailable for %s: %s", path, type(ex).__name__)
            return None

    @staticmethod
    def _track(data: dict[str, Any], album: dict[str, Any] | None = None) -> Track:
        album_data = album or data.get("album") or {}
        year = None
        release = album_data.get("release_date") or data.get("release_date")
        if isinstance(release, str) and len(release) >= 4 and release[:4].isdigit():
            year = int(release[:4])
        track_number = data.get("track_position") or data.get("track_number")
        return Track(
            artist=(data.get("artist") or {}).get("name") or "",
            title=data.get("title") or "",
            album=album_data.get("title") or "",
            deezer_id=int(data["id"]) if data.get("id") else None,
            album_id=int(album_data["id"]) if album_data.get("id") else None,
            duration=int(data["duration"]) if data.get("duration") else None,
            track_number=int(track_number) if track_number else None,
            year=year,
        )

    async def get_track(self, deezer_id: int) -> Track | None:
        payload = await self._get(f"/track/{int(deezer_id)}")
        return self._track(payload) if payload else None

    async def get_album(self, album_id: int) -> tuple[dict[str, Any] | None, list[Track]]:
        payload = await self._get(f"/album/{int(album_id)}")
        if not payload:
            return None, []
        tracks = []
        for position, item in enumerate((payload.get("tracks") or {}).get("data", []), 1):
            if not item.get("id"):
                continue
            track = self._track(item, payload)
            if track.track_number is None:
                track.track_number = position
            tracks.append(track)
        return payload, tracks

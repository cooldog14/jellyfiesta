from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlencode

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

    @staticmethod
    def summary(data: dict[str, Any], tracks: list[Track] | None = None) -> dict[str, Any]:
        artist = data.get("artist") or {}
        release = data.get("release_date") or ""
        year = int(release[:4]) if isinstance(release, str) and len(release) >= 4 and release[:4].isdigit() else None
        album_id = data.get("id")
        duration = data.get("duration")
        if duration is None and tracks:
            duration = sum(t.duration or 0 for t in tracks) or None
        count = data.get("nb_tracks")
        if count is None and tracks is not None:
            count = len(tracks)
        cover = data.get("cover_xl") or data.get("cover_big") or data.get("cover_medium") or data.get("cover")
        return {
            "id": int(album_id) if album_id else None,
            "title": data.get("title") or "",
            "artist": artist.get("name") or "",
            "year": year,
            "tracks": int(count) if count is not None else None,
            "duration": int(duration) if duration is not None else None,
            "cover": cover,
        }

    async def search_albums(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, min(int(limit), 50))
        payload = await self._get("/search/album?" + urlencode({"q": query, "limit": limit}))
        items = [item for item in (payload or {}).get("data", []) if isinstance(item, dict) and item.get("id")]
        details = await asyncio.gather(*(self._get(f"/album/{int(item['id'])}") for item in items))
        return [self.summary(detail or item) for item, detail in zip(items, details)]

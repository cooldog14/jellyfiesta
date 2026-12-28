from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Any

import httpx

from .models import Track, normalize
from .providers import AudioFile, AudioProvider

log = logging.getLogger("jellyfiesta.qobuz")

API_BASE = "https://www.qobuz.com/api.json/0.2/"
PLAY_BASE = "https://play.qobuz.com"
LOGIN_URL = PLAY_BASE + "/login"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:83.0) Gecko/20100101 Firefox/83.0"

_BUNDLE_URL_RE = re.compile(
    r'<script src="(/resources/\d+\.\d+\.\d+-[a-z]\d{3}/bundle\.js)"></script>'
)
_APP_ID_RE = re.compile(r'production:\{api:\{appId:"(\d{9})",appSecret:"\w{32}"')
_SEED_TIMEZONE_RE = re.compile(
    r'[a-z]\.initialSeed\("(?P<seed>[\w=]+)",window\.utimezone\.(?P<timezone>[a-z]+)\)',
    re.IGNORECASE,
)
_INFO_EXTRAS_TEMPLATE = (
    r'name:"\w+/(?P<timezone>{timezones})",info:"(?P<info>[\w=]+)",extras:"(?P<extras>[\w=]+)"'
)

_FLAC_24_HIGH = 27
_FLAC_24_LOW = 7
_FLAC_16 = 6
_MP3_320 = 5
_ALL_FORMATS = (_FLAC_24_HIGH, _FLAC_24_LOW, _FLAC_16, _MP3_320)
_FORMAT_IDS = {
    "FLAC": _FLAC_24_HIGH,
    "FLAC_24_HIGH": _FLAC_24_HIGH,
    "24_192": _FLAC_24_HIGH,
    "FLAC_24_LOW": _FLAC_24_LOW,
    "24_96": _FLAC_24_LOW,
    "FLAC_16": _FLAC_16,
    "CD": _FLAC_16,
    "MP3_320": _MP3_320,
    "MP3": _MP3_320,
}


def format_id(quality: str | None) -> int:
    return _FORMAT_IDS.get((quality or "").strip().upper(), _FLAC_24_HIGH)


def format_priority(quality: str | None) -> list[int]:
    preferred = format_id(quality)
    return list(_ALL_FORMATS[_ALL_FORMATS.index(preferred):])


def signature(track_id: str, format_id: int, timestamp: int, secret: str) -> str:
    payload = f"trackgetFileUrlformat_id{format_id}intentstreamtrack_id{track_id}{timestamp}{secret}"
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def parse_bundle(bundle_js: str) -> tuple[str, list[str]]:
    """Extract the web player's app ID and signing secrets from bundle.js."""
    app_match = _APP_ID_RE.search(bundle_js)
    if not app_match:
        raise ValueError("Could not extract Qobuz app ID from bundle")
    app_id = app_match.group(1)

    secrets: dict[str, list[str]] = {}
    for match in _SEED_TIMEZONE_RE.finditer(bundle_js):
        # qobuz-dl keeps the last seed for a timezone, then moves the second
        # timezone pair to the front before matching info/extras.
        secrets[match.group("timezone").lower()] = [match.group("seed")]
    if not secrets:
        raise ValueError("Could not extract Qobuz secret seeds from bundle")
    keys = list(secrets)
    if len(keys) > 1:
        second = keys[1]
        secrets = {second: secrets[second], **{k: v for k, v in secrets.items() if k != second}}

    timezones = "|".join(re.escape(k.capitalize()) for k in secrets)
    info_re = re.compile(_INFO_EXTRAS_TEMPLATE.format(timezones=timezones), re.IGNORECASE)
    for match in info_re.finditer(bundle_js):
        timezone = match.group("timezone").lower()
        if timezone in secrets:
            secrets[timezone].extend([match.group("info"), match.group("extras")])

    decoded: list[str] = []
    for parts in secrets.values():
        encoded = "".join(parts)
        if len(encoded) <= 44:
            continue
        try:
            value = base64.b64decode(encoded[:-44]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            log.warning("Qobuz bundle secret decode failed")
            continue
        if value:
            decoded.append(value)
    if not decoded:
        raise ValueError("Could not decode Qobuz secrets from bundle")
    return app_id, decoded


class QobuzProvider(AudioProvider):
    """Acquire a track through Qobuz's signed track/getFileUrl endpoint."""

    name = "qobuz"

    def __init__(
        self,
        user_auth_token: str,
        user_id: str,
        quality: str = "FLAC_24_HIGH",
        app_id: str = "",
        app_secret: str = "",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not user_auth_token or not user_id:
            raise ValueError("Qobuz user auth token and user ID are required")
        if bool(app_id) != bool(app_secret):
            raise ValueError("Qobuz App ID and App Secret must be set together")
        self.user_auth_token = user_auth_token
        self.user_id = user_id
        self.quality = quality or "FLAC_24_HIGH"
        self.timeout = timeout
        self.transport = transport
        self._explicit_app = bool(app_id and app_secret)
        self._app_id = app_id or None
        self._secrets = [app_secret] if app_secret else None

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        if not track.title:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self.transport,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                return await self._fetch(client, track, workdir)
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as ex:
            log.info("qobuz acquisition failed for %s: %s", track.key, type(ex).__name__)
            return None

    async def _fetch(self, client: httpx.AsyncClient, track: Track, workdir: Path) -> AudioFile | None:
        track_id = None
        for query in self._search_queries(track):
            items = await self._search_query(client, query)
            track_id = self._match(track, items)
            if track_id:
                break
        if not track_id:
            log.info("qobuz has no matching track for %s", track.key)
            return None

        media = await self._get_file_url(client, track_id)
        if not media:
            return None
        if media.get("sample") is True or float(media.get("sampling_rate") or 0) == 0:
            log.info("qobuz track %s is only available as a sample", track_id)
            return None

        mime = str(media.get("mime_type") or "").lower()
        extension = ".flac" if "flac" in mime else ".mp3"
        destination = workdir / f"qobuz{extension}"
        try:
            async with client.stream("GET", str(media["url"])) as response:
                response.raise_for_status()
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        handle.write(chunk)
            if destination.stat().st_size == 0:
                raise ValueError("Qobuz returned an empty track")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        log.info(
            "qobuz acquired track %s (%s-bit/%s kHz)",
            track_id,
            media.get("bit_depth", "?"),
            media.get("sampling_rate", "?"),
        )
        return AudioFile(destination, extension, self.name)

    @staticmethod
    def _search_queries(track: Track) -> list[str]:
        primary = " ".join(part for part in (track.artist, track.title) if part).strip()
        queries = [primary] if primary else []
        if track.artist and track.title and track.title != primary:
            queries.append(track.title)
        return list(dict.fromkeys(queries))

    async def _search_query(self, client: httpx.AsyncClient, query: str) -> list[dict[str, Any]]:
        for attempt in range(2):
            app_id, _ = await self._credentials(client)
            response = await client.get(
                API_BASE + "track/search",
                params={"query": query, "limit": "12", "app_id": app_id},
                headers=self._auth_headers(app_id),
            )
            if response.status_code in (401, 403) and attempt == 0 and not self._explicit_app:
                self._reset_bundle()
                continue
            response.raise_for_status()
            payload = response.json()
            tracks = payload.get("tracks") if isinstance(payload, dict) else None
            items = tracks.get("items") if isinstance(tracks, dict) else None
            return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        return []

    async def _get_file_url(self, client: httpx.AsyncClient, track_id: str) -> dict[str, Any] | None:
        for attempt in range(2):
            app_id, secrets = await self._credentials(client)
            unauthorized = False
            for fmt in format_priority(self.quality):
                for secret in secrets:
                    timestamp = int(time.time())
                    response = await client.get(
                        API_BASE + "track/getFileUrl",
                        params={
                            "format_id": str(fmt),
                            "intent": "stream",
                            "request_ts": str(timestamp),
                            "track_id": track_id,
                            "request_sig": signature(track_id, fmt, timestamp, secret),
                        },
                        headers=self._auth_headers(app_id),
                    )
                    if response.status_code in (401, 403):
                        unauthorized = True
                        continue
                    if response.status_code >= 400:
                        log.debug(
                            "qobuz getFileUrl failed track=%s format=%s status=%s",
                            track_id, fmt, response.status_code,
                        )
                        continue
                    try:
                        payload = response.json()
                    except ValueError:
                        continue
                    if isinstance(payload, dict) and isinstance(payload.get("url"), str) and payload["url"]:
                        return payload
            if unauthorized and attempt == 0 and not self._explicit_app:
                self._reset_bundle()
                continue
            return None
        return None

    async def _credentials(self, client: httpx.AsyncClient) -> tuple[str, list[str]]:
        if self._app_id and self._secrets:
            return self._app_id, self._secrets
        response = await client.get(LOGIN_URL)
        response.raise_for_status()
        match = _BUNDLE_URL_RE.search(response.text)
        if not match:
            raise ValueError("Could not find Qobuz bundle URL")
        bundle = await client.get(PLAY_BASE + match.group(1))
        bundle.raise_for_status()
        self._app_id, self._secrets = parse_bundle(bundle.text)
        log.info("loaded Qobuz web bundle app id %s (%d secrets)", self._app_id, len(self._secrets))
        return self._app_id, self._secrets

    def _reset_bundle(self) -> None:
        self._app_id = None
        self._secrets = None

    def _auth_headers(self, app_id: str) -> dict[str, str]:
        return {
            "X-App-Id": app_id,
            "X-User-Auth-Token": self.user_auth_token,
        }

    @classmethod
    def _match(cls, track: Track, items: list[dict[str, Any]]) -> str | None:
        want_title = normalize(track.title)
        want_artist = normalize(track.artist)
        want_album = normalize(track.album)
        if not want_title:
            return None
        scored: list[tuple[int, int, str]] = []
        for item in items:
            candidate_id = item.get("id")
            if candidate_id is None:
                continue
            if normalize(str(item.get("title") or "")) != want_title:
                continue
            if want_artist and not cls._artist_matches(want_artist, item):
                continue
            album = item.get("album") if isinstance(item.get("album"), dict) else {}
            candidate_album = normalize(str(album.get("title") or ""))
            album_match = 1 if want_album and candidate_album and (
                want_album == candidate_album
                or want_album in candidate_album
                or candidate_album in want_album
            ) else 0
            delta = 10**6
            if track.duration and item.get("duration"):
                try:
                    delta = abs(int(item["duration"]) - int(track.duration))
                except (TypeError, ValueError):
                    pass
            scored.append((album_match, -delta, str(candidate_id)))
        if not scored:
            return None
        scored.sort(reverse=True)
        return scored[0][2]

    @staticmethod
    def _artist_matches(want_artist: str, item: dict[str, Any]) -> bool:
        names: list[str] = []
        performer = item.get("performer")
        if isinstance(performer, dict) and performer.get("name"):
            names.append(normalize(str(performer["name"])))
        artists = item.get("artists")
        if isinstance(artists, list):
            for artist in artists:
                if isinstance(artist, dict) and artist.get("name"):
                    names.append(normalize(str(artist["name"])))
        names = [name for name in names if name]
        if not names:
            return False
        for name in names:
            if name == want_artist:
                return True
            if len(want_artist) >= 3 and len(name) >= 3 and (
                want_artist in name or name in want_artist
            ):
                return True
        return False

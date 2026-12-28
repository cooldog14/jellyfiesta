from __future__ import annotations

import binascii
import hashlib
import logging
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .models import Track
from .providers import AudioFile, AudioProvider, ProgressiveAudio

log = logging.getLogger("jellyfiesta.deezer")

CHUNK_SIZE = 2048
BF_SECRET = b"g4el58wc0zvf9na1"
BF_IV = bytes(range(8))
DEEZER_GW = "https://www.deezer.com/ajax/gw-light.php"
DEEZER_API = "https://api.deezer.com"
MEDIA_URL = "https://media.deezer.com/v1/get_url"

_ALL_FORMATS = [
    {"cipher": "BF_CBC_STRIPE", "format": "FLAC"},
    {"cipher": "BF_CBC_STRIPE", "format": "MP3_320"},
    {"cipher": "BF_CBC_STRIPE", "format": "MP3_128"},
]
_QUALITY_FORMATS = {
    "FLAC": _ALL_FORMATS,
    "MP3_320": _ALL_FORMATS[1:],
    "MP3_128": _ALL_FORMATS[2:],
}
_QUALITY_ORDER = ("FLAC", "MP3_320", "MP3_128")


def blowfish_key(track_id: str) -> bytes:
    digest = binascii.hexlify(hashlib.md5(str(track_id).encode("utf-8")).digest())
    return bytes(digest[i] ^ digest[i + 16] ^ BF_SECRET[i] for i in range(16))


def _decrypt_chunk(chunk: bytes, key: bytes) -> bytes:
    decryptor = Cipher(algorithms.Blowfish(key), modes.CBC(BF_IV)).decryptor()
    return decryptor.update(chunk) + decryptor.finalize()


class DeezerStripeDecryptor:
    """Undo Deezer's BF_CBC_STRIPE encryption.

    Every third full 2048-byte chunk (index % 3 == 0) is Blowfish-CBC
    encrypted with the track-id key and a fresh CBC chain; everything else,
    including a short final chunk, is clear.
    """

    def __init__(self, track_id: str):
        self._key = blowfish_key(track_id)
        self._buffer = bytearray()
        self._chunk_index = 0

    def update(self, data: bytes) -> bytes:
        self._buffer.extend(data)
        out = bytearray()
        while len(self._buffer) >= CHUNK_SIZE:
            chunk = bytes(self._buffer[:CHUNK_SIZE])
            del self._buffer[:CHUNK_SIZE]
            if self._chunk_index % 3 == 0:
                chunk = _decrypt_chunk(chunk, self._key)
            out.extend(chunk)
            self._chunk_index += 1
        return bytes(out)

    def finalize(self) -> bytes:
        tail = bytes(self._buffer)
        self._buffer.clear()
        return tail


class DeezerProvider(AudioProvider):
    """Acquire and decrypt a Deezer track using an ARL, like Octo-Fiesta."""

    name = "deezer"

    def __init__(
        self,
        arl: str,
        quality: str = "FLAC",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not arl:
            raise ValueError("Deezer ARL is required")
        self.arl = arl
        self.quality = (quality or "FLAC").upper()
        self.timeout = timeout
        self.transport = transport

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        audio = await self.open_stream(track, workdir)
        if audio is None:
            return None
        destination = workdir / f"deezer{audio.extension}"
        try:
            with destination.open("wb") as handle:
                async for clear in audio:
                    if clear:
                        handle.write(clear)
            if destination.stat().st_size == 0:
                raise ValueError("Deezer returned an empty track")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as ex:
            destination.unlink(missing_ok=True)
            log.info("deezer acquisition failed for %s: %s", track.key, type(ex).__name__)
            return None
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        finally:
            await audio.aclose()
        return AudioFile(destination, audio.extension, self.name)

    async def open_stream(self, track: Track, workdir: Path) -> AudioFile | ProgressiveAudio | None:
        if not track.deezer_id:
            return None
        client = httpx.AsyncClient(
            timeout=self.timeout,
            transport=self.transport,
            follow_redirects=True,
            cookies={"arl": self.arl},
        )
        response: httpx.Response | None = None
        try:
            track_id = str(int(track.deezer_id))
            api_token, license_token = await self._login(client)
            track_info = await self._public_track(client, track_id)
            if track_info.get("readable") is False:
                log.info("deezer track %s is not readable in this region", track_id)
                await client.aclose()
                return None

            track_token = str(track_info.get("track_token") or "")
            page_data = await self._page_track(client, track_id, api_token)
            if page_data.get("TRACK_TOKEN"):
                track_token = str(page_data["TRACK_TOKEN"])
            if not track_token:
                raise ValueError(f"Deezer track {track_id} has no track token")

            media = await self._media(client, track_token, license_token)
            if not media:
                await client.aclose()
                return None
            format_name, download_url = media
            extension = ".flac" if format_name == "FLAC" else ".mp3"
            request = client.build_request(
                "GET", download_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"}
            )
            response = await client.send(request, stream=True)
            response.raise_for_status()
            content_length = None
            raw_length = response.headers.get("content-length")
            if raw_length is not None:
                try:
                    parsed = int(raw_length)
                except ValueError:
                    parsed = 0
                if parsed > 0:
                    content_length = parsed
            decryptor = DeezerStripeDecryptor(track_id)

            async def chunks():
                async for data in response.aiter_bytes():
                    clear = decryptor.update(data)
                    if clear:
                        yield clear
                tail = decryptor.finalize()
                if tail:
                    yield tail

            async def close() -> None:
                try:
                    await response.aclose()
                finally:
                    await client.aclose()

            return ProgressiveAudio(extension, self.name, content_length, chunks(), close)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as ex:
            log.info("deezer acquisition failed for %s: %s", track.key, type(ex).__name__)
            try:
                if response is not None:
                    await response.aclose()
            finally:
                await client.aclose()
            return None
        except BaseException:
            try:
                if response is not None:
                    await response.aclose()
            finally:
                await client.aclose()
            raise

    async def _login(self, client: httpx.AsyncClient) -> tuple[str, str]:
        response = await client.post(
            DEEZER_GW + "?method=deezer.getUserData&input=3&api_version=1.0&api_token=null",
            json={},
        )
        response.raise_for_status()
        results = response.json().get("results") or {}
        api_token = results.get("checkForm")
        license_token = ((results.get("USER") or {}).get("OPTIONS") or {}).get("license_token")
        if not api_token or not license_token:
            raise ValueError("Invalid Deezer ARL")
        return str(api_token), str(license_token)

    async def _public_track(self, client: httpx.AsyncClient, track_id: str) -> dict[str, Any]:
        response = await client.get(f"{DEEZER_API}/track/{track_id}")
        response.raise_for_status()
        payload = response.json()
        if payload.get("error"):
            raise ValueError(f"Deezer API error for track {track_id}")
        return payload

    async def _page_track(self, client: httpx.AsyncClient, track_id: str, api_token: str) -> dict[str, Any]:
        try:
            response = await client.post(
                DEEZER_GW + f"?method=deezer.pageTrack&input=3&api_version=1.0&api_token={api_token}",
                json={"SNG_ID": track_id},
            )
            response.raise_for_status()
            payload = response.json()
            error = payload.get("error")
            if error:
                log.warning("deezer.pageTrack error for %s", track_id)
                return {}
            return ((payload.get("results") or {}).get("DATA") or {})
        except (httpx.HTTPError, ValueError) as ex:
            log.warning("deezer.pageTrack failed for %s: %s", track_id, type(ex).__name__)
            return {}

    async def _media(
        self, client: httpx.AsyncClient, track_token: str, license_token: str
    ) -> tuple[str, str] | None:
        response = await client.post(
            MEDIA_URL,
            json={
                "license_token": license_token,
                "media": [{"type": "FULL", "formats": _QUALITY_FORMATS.get(self.quality, _ALL_FORMATS)}],
                "track_tokens": [track_token],
            },
        )
        response.raise_for_status()
        data = response.json().get("data") or []
        media_items = (data[0].get("media") if data else None) or []
        available: dict[str, str] = {}
        for item in media_items:
            fmt = item.get("format")
            sources = item.get("sources") or []
            if fmt and sources and sources[0].get("url"):
                available[fmt] = str(sources[0]["url"])
        for quality in _QUALITY_ORDER:
            if quality in available:
                return quality, available[quality]
        return None

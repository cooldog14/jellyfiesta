import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from fiesta_engine.catalog import DeezerCatalog
from fiesta_engine.deezer import DeezerProvider, DeezerStripeDecryptor
from fiesta_engine.models import Track
from fiesta_engine.providers import provider_from_env


def cdn_key(track_id: str) -> bytes:
    digest = hashlib.md5(track_id.encode()).hexdigest().encode("ascii")
    return bytes(digest[i] ^ digest[i + 16] ^ b"g4el58wc0zvf9na1"[i] for i in range(16))


def encrypt_like_cdn(plain: bytes, track_id: str) -> bytes:
    encrypted = bytearray(plain)
    for chunk_index, offset in enumerate(range(0, len(plain) - 2047, 2048)):
        if chunk_index % 3:
            continue
        encryptor = Cipher(algorithms.Blowfish(cdn_key(track_id)), modes.CBC(bytes(range(8)))).encryptor()
        encrypted[offset:offset + 2048] = encryptor.update(plain[offset:offset + 2048]) + encryptor.finalize()
    return bytes(encrypted)


def decrypt_in_pieces(encrypted: bytes, track_id: str, sizes: list[int]) -> bytes:
    decryptor = DeezerStripeDecryptor(track_id)
    out = bytearray()
    offset = 0
    index = 0
    while offset < len(encrypted):
        size = sizes[index % len(sizes)]
        out.extend(decryptor.update(encrypted[offset:offset + size]))
        offset += size
        index += 1
    out.extend(decryptor.finalize())
    return bytes(out)


class DeezerStripeDecryptorTests(unittest.TestCase):
    def test_decrypts_every_third_chunk_regardless_of_read_boundaries(self):
        for length in (0, 100, 2048, 2049, 4096, 2048 * 7 + 1000):
            plain = bytes((i * 37 + 11) % 256 for i in range(length))
            encrypted = encrypt_like_cdn(plain, "3135556")
            for sizes in ([1], [7, 1000, 2048], [81920]):
                self.assertEqual(decrypt_in_pieces(encrypted, "3135556", sizes), plain)

    def test_wrong_track_key_does_not_recover_audio(self):
        plain = bytes(range(256)) * 32
        encrypted = encrypt_like_cdn(plain, "3135556")
        self.assertNotEqual(decrypt_in_pieces(encrypted, "1", [81920]), plain)


class DeezerCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_album_tracks_get_positions_when_deezer_omits_them(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "id": 1,
                "title": "Album",
                "artist": {"name": "Artist"},
                "tracks": {"data": [
                    {"id": 10, "title": "First", "artist": {"name": "Artist"}},
                    {"id": 11, "title": "Second", "artist": {"name": "Artist"}, "track_position": 7},
                ]},
            })

        catalog = DeezerCatalog(transport=httpx.MockTransport(handler))
        _, tracks = await catalog.get_album(1)
        self.assertEqual([t.track_number for t in tracks], [1, 7])

    async def test_search_albums_returns_summary_fields(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/search/album":
                seen["q"] = request.url.params["q"]
                seen["limit"] = request.url.params["limit"]
                return httpx.Response(200, json={"data": [
                    {"id": 1, "title": "Discovery"},
                    {"id": 2, "title": "Homework"},
                ]})
            if request.url.path == "/album/1":
                return httpx.Response(200, json={
                    "id": 1, "title": "Discovery", "artist": {"name": "Daft Punk"},
                    "release_date": "2001-03-07", "nb_tracks": 14, "duration": 3660,
                    "cover_xl": "https://cover/1.jpg",
                })
            if request.url.path == "/album/2":
                return httpx.Response(404)
            raise AssertionError(f"unexpected request: {request.url}")

        catalog = DeezerCatalog(transport=httpx.MockTransport(handler))
        results = await catalog.search_albums("daft punk", 5)
        self.assertEqual(seen, {"q": "daft punk", "limit": "5"})
        self.assertEqual(results[0], {
            "id": 1, "title": "Discovery", "artist": "Daft Punk", "year": 2001,
            "tracks": 14, "duration": 3660, "cover": "https://cover/1.jpg",
        })
        self.assertEqual(results[1]["id"], 2)
        self.assertEqual(results[1]["artist"], "")

    async def test_search_albums_empty_and_blank_queries(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(200, json={"data": []})

        catalog = DeezerCatalog(transport=httpx.MockTransport(handler))
        self.assertEqual(await catalog.search_albums("   "), [])
        self.assertEqual(await catalog.search_albums("nobody"), [])
        self.assertEqual(len(calls), 1)


class DeezerProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_logs_in_downloads_and_decrypts_flac(self):
        track_id = "3135556"
        plain = bytes((i * 13 + 5) % 256 for i in range(2048 * 4 + 123))
        encrypted = encrypt_like_cdn(plain, track_id)
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.params.get("method")
            if request.url.host == "www.deezer.com":
                seen[f"cookie_{method}"] = request.headers.get("cookie", "")
                if method == "deezer.getUserData":
                    return httpx.Response(
                        200,
                        json={
                            "results": {
                                "checkForm": "api-token",
                                "USER": {"OPTIONS": {"license_token": "license-token"}},
                            }
                        },
                        headers={"set-cookie": "sid=test-sid; Domain=.deezer.com; Path=/"},
                    )
                if method == "deezer.pageTrack":
                    seen["page_body"] = json.loads(request.content)
                    return httpx.Response(200, json={
                        "results": {"DATA": {"TRACK_TOKEN": "session-token"}}
                    })
            if request.url.host == "api.deezer.com":
                return httpx.Response(200, json={
                    "id": int(track_id),
                    "title": "Track",
                    "artist": {"name": "Artist"},
                    "readable": True,
                    "track_token": "public-token",
                })
            if request.url.host == "media.deezer.com":
                seen["media_cookie"] = request.headers.get("cookie", "")
                seen["media_body"] = json.loads(request.content)
                return httpx.Response(200, json={"data": [{"media": [
                    {"format": "FLAC", "sources": [{"url": "https://cdn.example/track.flac"}]},
                    {"format": "MP3_128", "sources": [{"url": "https://cdn.example/track.mp3"}]},
                ]}]})
            if request.url.host == "cdn.example":
                return httpx.Response(200, content=encrypted)
            raise AssertionError(f"unexpected request: {request.url}")

        provider = DeezerProvider("arl-test", transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            audio = await provider.fetch(Track(artist="Artist", title="Track", deezer_id=int(track_id)), workdir)
            self.assertIsNotNone(audio)
            self.assertEqual(audio.extension, ".flac")
            self.assertEqual(audio.source, "deezer")
            self.assertEqual(audio.path.read_bytes(), plain)
        self.assertIn("arl=arl-test", seen["cookie_deezer.getUserData"])
        self.assertIn("arl=arl-test", seen["cookie_deezer.pageTrack"])
        self.assertIn("sid=test-sid", seen["cookie_deezer.pageTrack"])
        self.assertIn("arl=arl-test", seen["media_cookie"])
        self.assertIn("sid=test-sid", seen["media_cookie"])
        self.assertEqual(seen["page_body"], {"SNG_ID": track_id})
        self.assertEqual(seen["media_body"]["license_token"], "license-token")
        self.assertEqual(seen["media_body"]["track_tokens"], ["session-token"])
        self.assertEqual(seen["media_body"]["media"][0]["formats"][0]["format"], "FLAC")

    async def test_deezer_open_stream_decrypts_and_reports_length(self):
        track_id = "3135556"
        plain = bytes((i * 17 + 3) % 256 for i in range(2048 * 4 + 123))
        encrypted = encrypt_like_cdn(plain, track_id)

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.params.get("method")
            if request.url.host == "www.deezer.com":
                if method == "deezer.getUserData":
                    return httpx.Response(200, json={
                        "results": {
                            "checkForm": "api-token",
                            "USER": {"OPTIONS": {"license_token": "license-token"}},
                        }
                    })
                if method == "deezer.pageTrack":
                    return httpx.Response(200, json={
                        "results": {"DATA": {"TRACK_TOKEN": "session-token"}}
                    })
            if request.url.host == "api.deezer.com":
                return httpx.Response(200, json={
                    "id": int(track_id), "title": "Track", "artist": {"name": "Artist"},
                    "readable": True, "track_token": "public-token",
                })
            if request.url.host == "media.deezer.com":
                return httpx.Response(200, json={"data": [{"media": [
                    {"format": "FLAC", "sources": [{"url": "https://cdn.example/track.flac"}]},
                ]}]})
            if request.url.host == "cdn.example":
                return httpx.Response(200, content=encrypted)
            raise AssertionError(f"unexpected request: {request.url}")

        provider = DeezerProvider("arl-test", transport=httpx.MockTransport(handler))
        track = Track(artist="Artist", title="Track", deezer_id=int(track_id))
        close_calls = []
        original_aclose = httpx.Response.aclose

        async def tracking_aclose(response_self):
            close_calls.append(response_self.status_code)
            return await original_aclose(response_self)

        with tempfile.TemporaryDirectory() as tmp, patch.object(httpx.Response, "aclose", tracking_aclose):
            audio = await provider.open_stream(track, Path(tmp))
            self.assertIsNotNone(audio)
            self.assertEqual(audio.extension, ".flac")
            self.assertEqual(audio.source, "deezer")
            self.assertEqual(audio.content_length, len(plain))
            chunks = [chunk async for chunk in audio]
            self.assertEqual(b"".join(chunks), plain)
            await audio.aclose()
            await audio.aclose()
            self.assertEqual(close_calls.count(200), 1)
            fetched = await provider.fetch(track, Path(tmp))
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched.extension, ".flac")
            self.assertEqual(fetched.source, "deezer")
            self.assertEqual(fetched.path.read_bytes(), plain)

    async def test_invalid_arl_returns_none_without_writing(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"results": {}})

        provider = DeezerProvider("bad-arl", transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            self.assertIsNone(await provider.fetch(Track(title="Track", deezer_id=1), workdir))
            self.assertEqual(list(workdir.iterdir()), [])

    def test_provider_from_env_enables_deezer_only_with_arl(self):
        with patch.dict(os.environ, {"DEEZER_ARL": "arl-test"}, clear=True):
            self.assertEqual(provider_from_env().name, "deezer")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(provider_from_env().name, "none")


if __name__ == "__main__":
    unittest.main()

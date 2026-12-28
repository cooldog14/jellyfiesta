import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from fiesta_engine.models import Track
from fiesta_engine.providers import provider_from_env
from fiesta_engine.qobuz import QobuzProvider, format_priority, parse_bundle, signature


def bundle_secret(secret: str) -> tuple[str, str, str]:
    encoded = base64.b64encode(secret.encode()).decode() + "A" * 44
    return encoded[:20], encoded[20:40], encoded[40:]


def bundle_js(app_id: str, secret_a: str, secret_b: str) -> str:
    seed_a, info_a, extras_a = bundle_secret(secret_a)
    seed_b, info_b, extras_b = bundle_secret(secret_b)
    return (
        f'production:{{api:{{appId:"{app_id}",appSecret:"{"a" * 32}"}}}}'
        f'a.initialSeed("{seed_a}",window.utimezone.germany)'
        f'b.initialSeed("{seed_b}",window.utimezone.france)'
        f'name:"play/France",info:"{info_b}",extras:"{extras_b}"'
        f'name:"play/Germany",info:"{info_a}",extras:"{extras_a}"'
    )


class QobuzBundleTests(unittest.TestCase):
    def test_parses_app_id_and_reordered_secrets(self):
        app_id, secrets = parse_bundle(bundle_js("123456789", "secret-germany", "secret-france"))
        self.assertEqual(app_id, "123456789")
        self.assertEqual(secrets, ["secret-france", "secret-germany"])

    def test_quality_priority_only_falls_back_to_lower_formats(self):
        self.assertEqual(format_priority("FLAC_24_HIGH"), [27, 7, 6, 5])
        self.assertEqual(format_priority("FLAC_16"), [6, 5])
        self.assertEqual(format_priority("MP3_320"), [5])

    def test_signature_matches_qobuz_request_format(self):
        self.assertEqual(
            signature("999", 27, 1700000000, "secret"),
            "a4ae3921824c013552c6f13fb1e315c1",
        )


class QobuzProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_downloads_matching_track_with_signed_url(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "www.qobuz.com" and request.url.path.endswith("track/search"):
                seen["search_headers"] = dict(request.headers)
                seen["search_app_id"] = request.url.params.get("app_id")
                return httpx.Response(200, json={"tracks": {"items": [
                    {"id": "1", "title": "Track (Live)", "performer": {"name": "Artist"}},
                    {"id": "999", "title": "Track", "performer": {"name": "Artist"},
                     "album": {"title": "Album"}, "duration": 201},
                ]}})
            if request.url.host == "www.qobuz.com" and request.url.path.endswith("track/getFileUrl"):
                seen["file_headers"] = dict(request.headers)
                seen["file_params"] = dict(request.url.params)
                return httpx.Response(200, json={
                    "url": "https://cdn.example/track.flac",
                    "mime_type": "audio/flac",
                    "bit_depth": 24,
                    "sampling_rate": 192.0,
                    "sample": False,
                })
            if request.url.host == "cdn.example":
                seen["cdn_headers"] = dict(request.headers)
                return httpx.Response(200, content=b"fLaC-test")
            raise AssertionError(f"unexpected request: {request.url}")

        provider = QobuzProvider(
            "token-test", "user-1", "FLAC_24_HIGH", "123456789", "app-secret",
            transport=httpx.MockTransport(handler),
        )
        with tempfile.TemporaryDirectory() as tmp:
            audio = await provider.fetch(
                Track(artist="Artist", title="Track", album="Album", duration=200), Path(tmp)
            )
            self.assertIsNotNone(audio)
            self.assertEqual(audio.extension, ".flac")
            self.assertEqual(audio.source, "qobuz")
            self.assertEqual(audio.path.read_bytes(), b"fLaC-test")

        self.assertEqual(seen["search_app_id"], "123456789")
        self.assertEqual(seen["search_headers"]["x-app-id"], "123456789")
        self.assertEqual(seen["search_headers"]["x-user-auth-token"], "token-test")
        self.assertEqual(seen["file_headers"]["x-app-id"], "123456789")
        params = seen["file_params"]
        self.assertEqual(params["track_id"], "999")
        self.assertEqual(params["format_id"], "27")
        self.assertEqual(params["intent"], "stream")
        self.assertEqual(
            params["request_sig"],
            signature("999", 27, int(params["request_ts"]), "app-secret"),
        )
        self.assertNotIn("x-user-auth-token", {k.lower() for k in seen["cdn_headers"]})

    async def test_sample_track_returns_none_without_downloading(self):
        cdn_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal cdn_called
            if request.url.path.endswith("track/search"):
                return httpx.Response(200, json={"tracks": {"items": [
                    {"id": "7", "title": "Track", "performer": {"name": "Artist"}},
                ]}})
            if request.url.path.endswith("track/getFileUrl"):
                return httpx.Response(200, json={
                    "url": "https://cdn.example/sample.flac",
                    "mime_type": "audio/flac",
                    "sampling_rate": 0,
                    "sample": True,
                })
            if request.url.host == "cdn.example":
                cdn_called = True
            raise AssertionError(f"unexpected request: {request.url}")

        provider = QobuzProvider(
            "token-test", "user-1", "FLAC_16", "123456789", "app-secret",
            transport=httpx.MockTransport(handler),
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = await provider.fetch(Track(artist="Artist", title="Track"), Path(tmp))
            self.assertIsNone(result)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        self.assertFalse(cdn_called)

    async def test_refreshes_scraped_bundle_after_unauthorized(self):
        bundles = [
            bundle_js("111111111", "old-secret", "old-secret-2"),
            bundle_js("222222222", "new-secret", "new-secret-2"),
        ]
        searches = []
        bundle_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal bundle_calls
            if request.url.host == "play.qobuz.com" and request.url.path == "/login":
                return httpx.Response(200, text='<script src="/resources/1.2.3-b001/bundle.js"></script>')
            if request.url.host == "play.qobuz.com" and request.url.path.endswith("bundle.js"):
                payload = bundles[bundle_calls]
                bundle_calls += 1
                return httpx.Response(200, text=payload)
            if request.url.path.endswith("track/search"):
                searches.append(request.url.params.get("app_id"))
                if len(searches) == 1:
                    return httpx.Response(401)
                return httpx.Response(200, json={"tracks": {"items": []}})
            raise AssertionError(f"unexpected request: {request.url}")

        provider = QobuzProvider("token-test", "user-1", transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(await provider.fetch(Track(artist="Artist", title="Track"), Path(tmp)))
        self.assertEqual(searches[:2], ["111111111", "222222222"])
        self.assertTrue(all(app_id == "222222222" for app_id in searches[1:]))
        self.assertEqual(bundle_calls, 2)

    def test_provider_from_env_orders_qobuz_before_deezer(self):
        env = {"QOBUZ_USER_AUTH_TOKEN": "token", "QOBUZ_USER_ID": "user", "DEEZER_ARL": "arl"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(provider_from_env().name, "qobuz+deezer")
        with patch.dict(os.environ, {"QOBUZ_USER_AUTH_TOKEN": "token", "QOBUZ_USER_ID": "user"}, clear=True):
            self.assertEqual(provider_from_env().name, "qobuz")
        with patch.dict(os.environ, {"QOBUZ_USER_AUTH_TOKEN": "token"}, clear=True):
            self.assertEqual(provider_from_env().name, "none")


if __name__ == "__main__":
    unittest.main()

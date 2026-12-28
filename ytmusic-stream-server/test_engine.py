import asyncio
from contextlib import asynccontextmanager
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import app
from fiesta_engine.engine import AcquisitionEngine, AcquisitionError, AcquisitionUnavailable, LocalTrackExists
from fiesta_engine.library import JellyfinLibrary, LocalHit
from fiesta_engine.models import Track
from fiesta_engine.providers import AudioFile, AudioProvider, ExternalProvider, FilesystemProvider, ManifestProvider, ProgressiveAudio, provider_from_env
from fiesta_engine.store import validate_audio_file
from fiesta_engine.streaming import file_response


def no_validation(path, track, expected_size):
    return None


class CountingProvider(AudioProvider):
    name = "counting"

    def __init__(self, data: bytes = b"fLaC-test"):
        self.calls = 0
        self.data = data

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        self.calls += 1
        path = workdir / "track.flac"
        path.write_bytes(self.data)
        return AudioFile(path, ".flac", self.name)


class StaticLibrary:
    configured = True

    def __init__(self, hit: LocalHit | None = None):
        self.hit = hit or LocalHit(False)

    async def find(self, track: Track) -> LocalHit:
        return self.hit


class FakeCatalog:
    def __init__(self, tracks=None):
        self.tracks = tracks or {}
        self.albums = {}
        self.album_meta = {}
        self.search_results = []

    async def get_track(self, deezer_id):
        return self.tracks.get(deezer_id)

    async def get_album(self, album_id):
        return self.album_meta.get(album_id), self.albums.get(album_id, [])

    async def search_albums(self, query, limit=10):
        return list(self.search_results[:limit])


@asynccontextmanager
async def running_app(engine):
    old = app._engine
    app._engine = engine
    config = uvicorn.Config(app.app, host="127.0.0.1", port=0, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + 5
        while not server.started and not task.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        if not server.started:
            if task.done():
                await task
            raise RuntimeError("uvicorn server failed to start")
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            yield client
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=5)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        app._engine = old
        await engine.close()


class ProgressiveProvider(AudioProvider):
    name = "progressive"

    def __init__(self):
        self.specs: dict[int, tuple[list[bytes], int | None, threading.Event | None, bool]] = {}
        self.calls: dict[int, int] = {}
        self.closed: list[str] = []

    def add(self, deezer_id: int, chunks: list[bytes], *, content_length: int | None = None,
            gate: threading.Event | None = None, fail_after_first: bool = False):
        self.specs[deezer_id] = (chunks, content_length, gate, fail_after_first)
        return self

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        return None

    async def open_stream(self, track: Track, workdir: Path):
        chunks, content_length, gate, fail_after_first = self.specs[track.deezer_id]
        self.calls[track.deezer_id] = self.calls.get(track.deezer_id, 0) + 1

        async def gen():
            for index, chunk in enumerate(chunks):
                if index == 1 and gate is not None:
                    await asyncio.to_thread(gate.wait, 5)
                yield chunk
                if index == 0 and fail_after_first:
                    raise RuntimeError("stream broke")

        async def close():
            self.closed.append(track.key)

        length = content_length if content_length is not None else sum(len(chunk) for chunk in chunks)
        return ProgressiveAudio(".flac", self.name, length, gen(), close)


class FlakyTrackProvider(AudioProvider):
    name = "flaky"

    def __init__(self, fail_ids: set[int] | None = None, fail_first_ids: set[int] | None = None):
        self.fail_ids = set(fail_ids or ())
        self.fail_first_ids = set(fail_first_ids or ())
        self.calls: dict[int, int] = {}

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        self.calls[track.deezer_id] = self.calls.get(track.deezer_id, 0) + 1
        if track.deezer_id in self.fail_ids:
            return None
        if track.deezer_id in self.fail_first_ids and self.calls[track.deezer_id] == 1:
            return None
        path = workdir / "track.flac"
        path.write_bytes(f"fLaC-{track.deezer_id}".encode())
        return AudioFile(path, ".flac", self.name)


class GatedRetryCatalog(FakeCatalog):
    def __init__(self):
        super().__init__()
        self.get_album_calls = 0
        self.retry_started = threading.Event()
        self.retry_gate = threading.Event()

    async def get_album(self, album_id):
        self.get_album_calls += 1
        if self.get_album_calls >= 2:
            self.retry_started.set()
            await asyncio.to_thread(self.retry_gate.wait, 5)
        return await super().get_album(album_id)


class JellyfinLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefers_owned_file_over_pathless_search_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp) / "music"
            owned = music / "Artist" / "Song.flac"
            owned.parent.mkdir(parents=True)
            owned.write_bytes(b"fLaC-owned")

            def handler(request: httpx.Request) -> httpx.Response:
                self.assertEqual(request.url.params["SearchTerm"], "Song")
                return httpx.Response(200, json={"Items": [
                    {"Name": "Song", "Artists": ["Artist"], "ProviderIds": {"DeezerTrack": "123"}},
                    {"Name": "Song", "Artists": ["Artist"], "Path": "/data/media/music/Artist/Song.flac"},
                ]})

            library = JellyfinLibrary(
                "http://jellyfin", "key", str(music), "/data/media/music",
                transport=httpx.MockTransport(handler),
            )
            hit = await library.find(Track(artist="Artist", title="Song", deezer_id=123))
            self.assertTrue(hit.found)
            self.assertEqual(hit.path, owned)

    async def test_pathless_online_results_are_not_owned(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"Items": [
                {"Name": "Song", "Artists": ["Artist"], "ProviderIds": {"DeezerTrack": "123"}},
            ]})

        library = JellyfinLibrary(
            "http://jellyfin", "key", None, "/data/media/music",
            transport=httpx.MockTransport(handler),
        )
        hit = await library.find(Track(artist="Artist", title="Song", deezer_id=123))
        self.assertFalse(hit.found)


class ExplodingCatalog:
    async def get_track(self, deezer_id):
        raise AssertionError("cached track must not fetch Deezer metadata")

    async def get_album(self, album_id):
        return None, []


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_preparation_does_not_acquire_or_hide_a_new_local_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = CountingProvider()
            library = StaticLibrary()
            track = Track(deezer_id=42)
            meta = Track(deezer_id=42, title="Song", artist="Artist", album="Album")
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, library, FakeCatalog({42: meta}),
                validator=no_validation,
            )
            await engine.prepare(track)
            self.assertEqual(provider.calls, 0)
            self.assertFalse(engine.store.snapshot())
            owned = root / "song.flac"
            owned.write_bytes(b"fLaC-local")
            library.hit = LocalHit(True, owned)
            engine.catalog = ExplodingCatalog()
            self.assertEqual(await engine.resolve(track), owned)
            self.assertEqual(provider.calls, 0)
            await engine.close()

    async def test_cached_track_resolves_without_metadata_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            path = inbox / "cached.flac"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"fLaC-cached")
            engine = AcquisitionEngine(
                inbox, root / "state", CountingProvider(), StaticLibrary(), ExplodingCatalog(),
                validator=no_validation,
            )
            engine.store.record(Track(artist="Artist", title="Song", deezer_id=42, album_id=9), path)
            resolved = await engine.resolve(Track(deezer_id=42, album_id=9))
            self.assertEqual(resolved, path)
            self.assertFalse(engine._album_tasks)
            await engine.close()

    async def test_cached_playback_backfills_missing_album_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = CountingProvider()
            catalog = FakeCatalog()
            album = [
                Track(artist="Artist", title="One", album="Album", deezer_id=1, album_id=9, track_number=1),
                Track(artist="Artist", title="Two", album="Album", deezer_id=2, album_id=9, track_number=2),
            ]
            catalog.albums[9] = album
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), catalog, album_delay=0,
                validator=no_validation,
            )
            await engine.resolve(album[0])
            await engine.resolve(album[0], complete_album=True)
            await asyncio.gather(*list(engine._tasks))
            self.assertEqual(provider.calls, 2)
            self.assertEqual(set(engine.store.snapshot()), {'deezer:1', 'deezer:2'})
            self.assertEqual(engine.albums.get(9)["status"], "done")
            await engine.resolve(album[0], complete_album=True)
            self.assertFalse(engine._album_tasks)
            self.assertEqual(provider.calls, 2)
            await engine.close()

    async def test_playback_acquires_remaining_album_tracks_with_delay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = CountingProvider()
            catalog = FakeCatalog()
            album = [
                Track(artist="Artist", title="One", album="Album", deezer_id=1, album_id=9, track_number=1),
                Track(artist="Artist", title="Two", album="Album", deezer_id=2, album_id=9, track_number=2),
                Track(artist="Artist", title="Three", album="Album", deezer_id=3, album_id=9, track_number=3),
            ]
            catalog.albums[9] = album
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), catalog, album_delay=0.05,
                validator=no_validation,
            )
            started = asyncio.get_running_loop().time()
            path = await engine.resolve(album[0], complete_album=True)
            self.assertTrue(path.is_file())
            await asyncio.gather(*list(engine._tasks))
            self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.13)
            self.assertEqual(provider.calls, 3)
            self.assertEqual(set(engine.store.snapshot()), {track.key for track in album})
            self.assertEqual(engine.albums.get(9)["status"], "done")
            self.assertFalse(engine._album_tasks)
            await engine.close()

    async def test_filesystem_provider_acquires_tagged_track_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / "Artist - Song.flac").write_bytes(b"fLaC-owned")
            provider = FilesystemProvider(source)
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog(),
                validator=no_validation,
            )
            track = Track(artist="Artist", title="Song", album="Album", deezer_id=42)
            path = await engine.resolve(track)
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), b"fLaC-owned")
            self.assertEqual(path.parent.name, "Album")
            self.assertIn(path, list((root / "inbox").rglob("*")))
            again = await engine.resolve(track)
            self.assertEqual(path, again)
            self.assertEqual(engine.store.snapshot()[track.key]["deezer_id"], 42)
            await engine.close()

    async def test_local_hit_is_not_downloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / "owned.flac"
            local.write_bytes(b"local")
            provider = CountingProvider()
            engine = AcquisitionEngine(root / "inbox", root / "state", provider,
                                       StaticLibrary(LocalHit(True, local)), FakeCatalog(),
                                       validator=no_validation)
            path = await engine.resolve(Track(artist="A", title="T", deezer_id=1))
            self.assertEqual(path, local)
            self.assertEqual(provider.calls, 0)
            with self.assertRaises(LocalTrackExists):
                engine2 = AcquisitionEngine(root / "inbox2", root / "state2", provider,
                                            StaticLibrary(LocalHit(True, None)), FakeCatalog(),
                                            validator=no_validation)
                await engine2.resolve(Track(artist="A", title="T", deezer_id=2))
            await engine.close()
            await engine2.close()

    async def test_no_provider_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(b""),
                                       StaticLibrary(), FakeCatalog(), validator=no_validation)
            with self.assertRaises(AcquisitionUnavailable):
                await engine.resolve(Track(artist="A", title="T", deezer_id=3))
            await engine.close()

    async def test_range_and_head_file_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.flac"
            path.write_bytes(b"0123456789")
            build2 = FastAPI()

            @build2.api_route("/f", methods=["GET", "HEAD"])
            async def get_f(request: Request):
                return await file_response(request, path)

            with TestClient(build2) as client:
                whole = client.get("/f")
                self.assertEqual(whole.status_code, 200)
                self.assertEqual(whole.content, b"0123456789")
                self.assertEqual(whole.headers["content-type"], "audio/flac")
                part = client.get("/f", headers={"Range": "bytes=2-5"})
                self.assertEqual(part.status_code, 206)
                self.assertEqual(part.content, b"2345")
                self.assertEqual(part.headers["content-range"], "bytes 2-5/10")
                self.assertEqual(client.head("/f").status_code, 200)
                self.assertEqual(client.get("/f", headers={"Range": "bytes=99-100"}).status_code, 416)

    async def test_external_provider_is_explicit_noop_without_backend(self):
        provider = ExternalProvider()
        self.assertEqual(provider.name, "external-no-op")
        self.assertIsNone(await provider.fetch(Track(artist="A", title="T"), Path("/tmp")))
        with patch.dict("os.environ", {"ACQUISITION_EXTERNAL_PROVIDER": "missing_module:factory"}, clear=True):
            self.assertEqual(provider_from_env().name, "external-no-op")

    async def test_manifest_rejects_unapproved_http_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text('{"deezer:1": {"url": "http://example.com/a.flac"}}')
            provider = ManifestProvider(manifest, {"allowed.example"})
            self.assertIsNone(await provider.fetch(Track(deezer_id=1), Path(tmp)))

    async def test_app_stream_completes_album_while_serving_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / "Artist - Song.flac").write_bytes(b"fLaC")
            (source / "Artist - Next.flac").write_bytes(b"fLaC-next")
            catalog = FakeCatalog()
            catalog.albums[9] = [
                Track(artist="Artist", title="Song", album="Album", deezer_id=42, album_id=9, track_number=1),
                Track(artist="Artist", title="Next", album="Album", deezer_id=43, album_id=9, track_number=2),
            ]
            engine = AcquisitionEngine(root / "inbox", root / "state", FilesystemProvider(source),
                                       StaticLibrary(), catalog, album_delay=0, validator=no_validation)
            old = app._engine
            app._engine = engine
            try:
                with TestClient(app.app) as client:
                    response = client.get('/stream', params={
                        'artist': 'Artist', 'title': 'Song', 'deezer_id': 42, 'album_id': 9, 'album': 'Album'
                    })
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.content.startswith(b'fLaC'))
                    deadline = time.monotonic() + 2
                    while engine._tasks and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(set(engine.store.snapshot()), {'deezer:42', 'deezer:43'})
            finally:
                app._engine = old
                await engine.close()

    async def test_app_stream_uses_engine_and_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / "Artist - Song.flac").write_bytes(b"fLaC")
            engine = AcquisitionEngine(root / "inbox", root / "state", FilesystemProvider(source),
                                       StaticLibrary(), FakeCatalog(), validator=no_validation)
            old = app._engine
            app._engine = engine
            try:
                with TestClient(app.app) as client:
                    response = client.get('/stream', params={'artist': 'Artist', 'title': 'Song', 'deezer_id': 42})
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.content.startswith(b'fLaC'))
                    downloaded = client.post('/download', params={'deezer_id': 42, 'artist': 'Artist', 'title': 'Song'})
                    self.assertEqual(downloaded.status_code, 200)
                    self.assertTrue(downloaded.json()['ok'])
            finally:
                app._engine = old
                await engine.close()


class ProgressiveStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_progressive_stream_starts_before_download_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate = threading.Event()
            part1 = b"fLaC-part1-"
            part2 = b"part2"
            provider = ProgressiveProvider().add(1, [part1, part2], gate=gate)
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog(),
                stream_grace_seconds=0.02, validator=no_validation,
            )
            async with running_app(engine) as client:
                async with client.stream("GET", "/stream", params={
                    "artist": "A", "title": "T", "deezer_id": 1,
                }) as response:
                    self.assertEqual(response.status_code, 200)
                    iterator = response.aiter_bytes()
                    first = await iterator.__anext__()
                    self.assertEqual(first, part1)
                    self.assertFalse(gate.is_set())
                    gate.set()
                    rest = b"".join([chunk async for chunk in iterator])
                    self.assertEqual(first + rest, part1 + part2)
                track = Track(artist="A", title="T", deezer_id=1)
                deadline = time.monotonic() + 2
                while engine.store.lookup(track) is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                final = engine.store.lookup(track)
                self.assertIsNotNone(final)
                self.assertEqual(final.read_bytes(), part1 + part2)

    async def test_stream_size_mismatch_and_midstream_failure_publish_nothing(self):
        part1 = b"fLaC-part1-"
        part2 = b"part2"
        total = len(part1) + len(part2)
        for name, fail_mid in (("mismatch", False), ("midstream", True)):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                provider = ProgressiveProvider().add(
                    1, [part1], content_length=total, fail_after_first=fail_mid
                )
                engine = AcquisitionEngine(
                    root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog(),
                    stream_grace_seconds=0.02, validator=no_validation,
                )
                old = app._engine
                app._engine = engine
                try:
                    with TestClient(app.app) as client:
                        aborted = False
                        try:
                            response = client.get("/stream", params={
                                "artist": "A", "title": "T", "deezer_id": 1,
                            })
                            aborted = len(response.content) < total
                        except Exception:
                            aborted = True
                        self.assertTrue(aborted, "truncated transfer must abort the stream")
                        deadline = time.monotonic() + 2
                        while time.monotonic() < deadline:
                            streams = root / "state" / "streams"
                            parts = list(streams.glob("*.part")) if streams.exists() else []
                            if not parts and not engine._transfer_tasks:
                                break
                            time.sleep(0.01)
                        streams = root / "state" / "streams"
                        self.assertEqual(list(streams.glob("*.part")) if streams.exists() else [], [])
                        self.assertEqual(engine.store.snapshot(), {})
                        self.assertEqual(
                            [p for p in (root / "inbox").rglob("*") if p.is_file()], []
                        )
                finally:
                    app._engine = old
                    await engine.close()

    async def test_invalid_audio_rejected_before_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = ProgressiveProvider().add(1, [b"not-audio"])
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog(),
                stream_grace_seconds=0.02, validator=validate_audio_file,
            )
            try:
                with self.assertRaises(AcquisitionError):
                    await engine.resolve(Track(artist="A", title="T", deezer_id=1))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    streams = root / "state" / "streams"
                    parts = list(streams.glob("*.part")) if streams.exists() else []
                    if not parts and not engine._transfer_tasks:
                        break
                    await asyncio.sleep(0.01)
                streams = root / "state" / "streams"
                self.assertEqual(list(streams.glob("*.part")) if streams.exists() else [], [])
                self.assertEqual(engine.store.snapshot(), {})
                self.assertEqual([p for p in (root / "inbox").rglob("*") if p.is_file()], [])
            finally:
                await engine.close()

    async def test_existing_destination_with_different_content_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = CountingProvider(b"fLaC-newer-data")
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog(),
                validator=no_validation,
            )
            track = Track(artist="Artist", title="Song", album="Album", deezer_id=42)
            destination = engine.store.destination(track, ".flac")
            destination.parent.mkdir(parents=True)
            destination.write_bytes(b"existing")
            try:
                with self.assertRaises(AcquisitionError):
                    await engine.resolve(track)
                self.assertEqual(destination.read_bytes(), b"existing")
                staging = root / "inbox" / ".jellyfiesta-staging"
                self.assertEqual(list(staging.glob("*")) if staging.exists() else [], [])
                self.assertEqual(engine.store.snapshot(), {})
            finally:
                await engine.close()

    async def test_stream_range_zero_is_progressive_and_nonzero_waits_complete(self):
        part1 = b"aaaa"
        part2 = b"bbbb"
        full = part1 + part2
        size = len(full)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate1 = threading.Event()
            gate2 = threading.Event()
            provider = ProgressiveProvider()
            provider.add(1, [part1, part2], gate=gate1)
            provider.add(2, [part1, part2], gate=gate2)
            provider.add(3, [part1, part2])
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog(),
                stream_grace_seconds=0.02, validator=no_validation,
            )
            async with running_app(engine) as client:
                async with client.stream(
                    "GET", "/stream",
                    params={"artist": "A", "title": "T", "deezer_id": 1},
                    headers={"Range": "bytes=0-"},
                ) as response:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.headers["content-range"], f"bytes 0-{size - 1}/{size}")
                    iterator = response.aiter_bytes()
                    first = await iterator.__anext__()
                    self.assertEqual(first, part1)
                    self.assertFalse(gate1.is_set())
                    gate1.set()
                    rest = b"".join([chunk async for chunk in iterator])
                    self.assertEqual(first + rest, full)

                timer = threading.Timer(0.1, gate2.set)
                timer.start()
                started = time.monotonic()
                try:
                    response = await client.get("/stream", params={
                        "artist": "A", "title": "T", "deezer_id": 2,
                    }, headers={"Range": "bytes=1-"})
                finally:
                    timer.cancel()
                self.assertGreaterEqual(time.monotonic() - started, 0.08)
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.headers["content-range"], f"bytes 1-{size - 1}/{size}")
                self.assertEqual(response.content, full[1:])

                response = await client.get("/stream", params={
                    "artist": "A", "title": "T", "deezer_id": 3,
                }, headers={"Range": "bytes=999999-"})
                self.assertEqual(response.status_code, 416)
                self.assertEqual(response.headers["content-range"], f"bytes */{size}")
                self.assertEqual(response.headers["accept-ranges"], "bytes")
                deadline = time.monotonic() + 2
                while engine._transfer_tasks and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)

    async def test_background_album_does_not_block_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_gate = threading.Event()
            play_gate = threading.Event()
            provider = ProgressiveProvider()
            provider.add(101, [b"album-1", b"album-2"], gate=album_gate)
            provider.add(102, [b"play-1", b"play-2"], gate=play_gate)
            catalog = FakeCatalog()
            catalog.albums[7] = [
                Track(artist="A", title="AlbumTrack", album="Album", deezer_id=101,
                      album_id=7, track_number=1),
            ]
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), catalog,
                max_playback=1, max_background=1, album_delay=0, album_retry_base=0.01,
                stream_grace_seconds=0.02, validator=no_validation,
            )
            async with running_app(engine) as client:
                created = await client.post("/jobs/acquire-album", json={"album_id": 7})
                self.assertEqual(created.status_code, 202)
                job_id = created.json()["job_id"]
                deadline = time.monotonic() + 2
                while provider.calls.get(101, 0) < 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertGreaterEqual(provider.calls.get(101, 0), 1)
                async with client.stream("GET", "/stream", params={
                    "artist": "A", "title": "Play", "deezer_id": 102,
                }) as response:
                    self.assertEqual(response.status_code, 200)
                    iterator = response.aiter_bytes()
                    first = await iterator.__anext__()
                    self.assertEqual(first, b"play-1")
                    self.assertFalse(album_gate.is_set())
                    self.assertEqual(engine.get_album_job(job_id)["status"], "running")
                    play_gate.set()
                    rest = b"".join([chunk async for chunk in iterator])
                    self.assertEqual(first + rest, b"play-1play-2")
                album_gate.set()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    job = engine.get_album_job(job_id)
                    if job["status"] in ("done", "failed"):
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(job["status"], "done")
                self.assertTrue(all(Path(path).is_file() for path in job["files"]))
                self.assertIsNotNone(engine.store.lookup(
                    Track(artist="A", title="Play", deezer_id=102)
                ))

    async def test_album_manifest_retries_then_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FlakyTrackProvider(fail_first_ids={2})
            catalog = GatedRetryCatalog()
            catalog.albums[9] = [
                Track(artist="A", title="One", album="Album", deezer_id=1, album_id=9, track_number=1),
                Track(artist="A", title="Two", album="Album", deezer_id=2, album_id=9, track_number=2),
            ]
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), catalog,
                album_delay=0, album_retry_base=0.01, validator=no_validation,
            )
            try:
                engine._schedule_album(9)
                await asyncio.to_thread(catalog.retry_started.wait, 2)
                self.assertTrue(catalog.retry_started.is_set())
                manifest = engine.albums.get(9)
                self.assertEqual(manifest["status"], "failed")
                self.assertEqual(manifest["tracks"]["deezer:2"]["status"], "failed")
                self.assertEqual(provider.calls.get(2), 1)
                catalog.retry_gate.set()
                await asyncio.gather(*list(engine._tasks))
                manifest = engine.albums.get(9)
                self.assertEqual(manifest["status"], "done")
                self.assertEqual(provider.calls.get(2), 2)
                for entry in manifest["tracks"].values():
                    self.assertEqual(entry["status"], "done")
                    self.assertTrue(Path(entry["path"]).is_file())
            finally:
                await engine.close()

    async def test_album_manifest_persists_and_resumes_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = FakeCatalog()
            catalog.albums[9] = [
                Track(artist="A", title="One", album="Album", deezer_id=1, album_id=9, track_number=1),
                Track(artist="A", title="Two", album="Album", deezer_id=2, album_id=9, track_number=2),
            ]
            first_provider = FlakyTrackProvider(fail_ids={2})
            first = AcquisitionEngine(
                root / "inbox", root / "state", first_provider, StaticLibrary(), catalog,
                album_delay=0, album_retry_base=0.01, validator=no_validation,
            )
            try:
                first._schedule_album(9)
                await asyncio.gather(*list(first._tasks))
                manifest = first.albums.get(9)
                self.assertEqual(manifest["status"], "failed")
                self.assertEqual(manifest["tracks"]["deezer:1"]["status"], "done")
                self.assertEqual(manifest["tracks"]["deezer:2"]["attempts"], 3)
                self.assertEqual(first_provider.calls.get(1), 1)
            finally:
                await first.close()

            work = root / "state" / "work"
            work.mkdir(parents=True, exist_ok=True)
            stale_work = work / "stale-work"
            stale_work.mkdir()
            (stale_work / "x").write_bytes(b"x")
            streams = root / "state" / "streams"
            streams.mkdir(parents=True, exist_ok=True)
            stale_stream = streams / "stale.part"
            stale_stream.write_bytes(b"x")
            staging = root / "inbox" / ".jellyfiesta-staging"
            staging.mkdir(parents=True, exist_ok=True)
            stale_stage = staging / "stale.flac.part"
            stale_stage.write_bytes(b"x")

            second_provider = FlakyTrackProvider()
            restarted = AcquisitionEngine(
                root / "inbox", root / "state", second_provider, StaticLibrary(), catalog,
                album_delay=0, album_retry_base=0.01, validator=no_validation,
            )
            try:
                self.assertFalse(stale_work.exists())
                self.assertFalse(stale_stream.exists())
                self.assertFalse(stale_stage.exists())
                self.assertEqual(restarted.albums.get(9)["status"], "failed")
                await restarted.start()
                await asyncio.gather(*list(restarted._tasks))
                manifest = restarted.albums.get(9)
                self.assertEqual(manifest["status"], "done")
                self.assertIsNone(second_provider.calls.get(1))
                self.assertEqual(second_provider.calls.get(2), 1)
                for entry in manifest["tracks"].values():
                    self.assertEqual(entry["status"], "done")
                    self.assertTrue(Path(entry["path"]).is_file())
            finally:
                await restarted.close()


class SlowProvider(CountingProvider):
    def __init__(self):
        super().__init__()
        self.active = 0
        self.max_active = 0

    async def fetch(self, track, workdir):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.01)
            return await super().fetch(track, workdir)
        finally:
            self.active -= 1


class AlbumJobTests(unittest.IsolatedAsyncioTestCase):
    async def _wait_job(self, engine, job_id):
        for _ in range(2000):
            job = engine.get_album_job(job_id)
            if job["status"] in ("done", "failed"):
                return job
            await asyncio.sleep(0.001)
        self.fail("album job did not finish")

    async def test_job_lifecycle_deduplicates_active_album_and_skips_cached_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = CountingProvider()
            catalog = FakeCatalog()
            catalog.albums[10] = [
                Track(artist="Artist", title="One", album="Album", deezer_id=1, album_id=10),
                Track(artist="Artist", title="Two", album="Album", deezer_id=2, album_id=10),
            ]
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), catalog,
                validator=no_validation,
            )
            job = engine.create_album_job(10)
            self.assertEqual(job["status"], "queued")
            duplicate = engine.create_album_job(10)
            self.assertEqual(duplicate["job_id"], job["job_id"])
            done = await self._wait_job(engine, job["job_id"])
            self.assertEqual(done["status"], "done")
            self.assertIsNone(done["error"])
            self.assertEqual(done["total_tracks"], 2)
            self.assertEqual(done["completed_tracks"], 2)
            self.assertEqual(len(done["acquired"]), 2)
            self.assertEqual(len(done["files"]), 2)
            self.assertTrue(all(Path(path).is_file() for path in done["files"]))
            self.assertEqual(provider.calls, 2)

            again = engine.create_album_job(10)
            self.assertNotEqual(again["job_id"], job["job_id"])
            done_again = await self._wait_job(engine, again["job_id"])
            self.assertEqual(done_again["status"], "done")
            self.assertEqual(done_again["acquired"], [])
            self.assertEqual(len(done_again["skipped"]), 2)
            self.assertEqual(provider.calls, 2)
            await engine.close()

    async def test_failed_job_reports_error_and_no_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = AcquisitionEngine(
                root / "inbox", root / "state", CountingProvider(), StaticLibrary(), FakeCatalog(),
                validator=no_validation,
            )
            job = engine.create_album_job(99)
            failed = await self._wait_job(engine, job["job_id"])
            self.assertEqual(failed["status"], "failed")
            self.assertIn("unavailable", failed["error"])
            self.assertEqual(failed["files"], [])
            await engine.close()

    async def test_album_jobs_are_serialized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = SlowProvider()
            catalog = FakeCatalog()
            catalog.albums[1] = [Track(artist="A", title="One", album="First", deezer_id=1, album_id=1)]
            catalog.albums[2] = [Track(artist="A", title="Two", album="Second", deezer_id=2, album_id=2)]
            engine = AcquisitionEngine(
                root / "inbox", root / "state", provider, StaticLibrary(), catalog,
                validator=no_validation,
            )
            first = engine.create_album_job(1)
            second = engine.create_album_job(2)
            await self._wait_job(engine, first["job_id"])
            await self._wait_job(engine, second["job_id"])
            self.assertEqual(provider.max_active, 1)
            await engine.close()

    async def test_jobs_persist_and_queued_jobs_resume_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = FakeCatalog()
            catalog.albums[10] = [
                Track(artist="Artist", title="One", album="Album", deezer_id=1, album_id=10),
                Track(artist="Artist", title="Two", album="Album", deezer_id=2, album_id=10),
            ]
            first = AcquisitionEngine(
                root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog,
                validator=no_validation,
            )
            job = first.create_album_job(10)
            done = await self._wait_job(first, job["job_id"])
            self.assertEqual(done["status"], "done")
            await first.close()

            restarted = AcquisitionEngine(
                root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog,
                validator=no_validation,
            )
            self.assertEqual(restarted.get_album_job(job["job_id"])["status"], "done")
            await restarted.close()

            # Simulate a job interrupted mid-run: it must resume from persisted state.
            restarted._jobs[job["job_id"]]["status"] = "running"
            restarted._jobs[job["job_id"]]["files"] = []
            restarted._save_jobs()
            resumed = AcquisitionEngine(
                root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog,
                validator=no_validation,
            )
            await resumed.start()
            final = await self._wait_job(resumed, job["job_id"])
            self.assertEqual(final["status"], "done")
            self.assertEqual(len(final["skipped"]), 2)
            await resumed.close()


class AlbumApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_album_search_detail_and_job_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = FakeCatalog()
            catalog.album_meta[10] = {
                "id": 10, "title": "Album", "artist": {"name": "Artist"},
                "release_date": "2020-02-03", "nb_tracks": 1, "duration": 180,
                "cover_xl": "https://cover/10.jpg",
            }
            catalog.albums[10] = [Track(artist="Artist", title="Song", album="Album", deezer_id=42, album_id=10)]
            catalog.search_results = [{"id": 10, "title": "Album", "artist": "Artist", "year": 2020,
                                       "tracks": 1, "duration": 180, "cover": "https://cover/10.jpg"}]
            engine = AcquisitionEngine(
                root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog,
                validator=no_validation,
            )
            old = app._engine
            app._engine = engine
            try:
                with TestClient(app.app) as client:
                    found = client.get("/search/albums", params={"q": "Album", "limit": 5})
                    self.assertEqual(found.status_code, 200)
                    self.assertEqual(found.json()["results"], catalog.search_results)
                    detail = client.get("/albums/10")
                    self.assertEqual(detail.status_code, 200)
                    self.assertEqual(detail.json()["album"]["title"], "Album")
                    self.assertEqual(detail.json()["tracks"][0]["deezer_id"], 42)
                    self.assertEqual(client.get("/albums/99").status_code, 404)

                    created = client.post("/jobs/acquire-album", json={"album_id": 10})
                    self.assertEqual(created.status_code, 202)
                    job_id = created.json()["job_id"]
                    for _ in range(2000):
                        polled = client.get(f"/jobs/{job_id}").json()
                        if polled["status"] in ("done", "failed"):
                            break
                        time.sleep(0.001)
                    self.assertEqual(polled["status"], "done")
                    self.assertEqual(len(polled["files"]), 1)
                    self.assertEqual(client.get("/jobs/unknown").status_code, 404)
                    self.assertEqual(client.get("/search/albums", params={"q": ""}).status_code, 422)
                    self.assertEqual(client.get("/health").status_code, 200)
                    self.assertEqual(client.get("/queue").status_code, 200)
            finally:
                app._engine = old
                await engine.close()


if __name__ == "__main__":
    unittest.main()

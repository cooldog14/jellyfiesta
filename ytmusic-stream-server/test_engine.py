import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import app
from fiesta_engine.engine import AcquisitionEngine, AcquisitionUnavailable, LocalTrackExists
from fiesta_engine.library import JellyfinLibrary, LocalHit
from fiesta_engine.models import Track
from fiesta_engine.providers import AudioFile, AudioProvider, ExternalProvider, FilesystemProvider, ManifestProvider, provider_from_env
from fiesta_engine.streaming import file_response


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
            engine = AcquisitionEngine(root / "inbox", root / "state", provider, library, FakeCatalog({42: meta}))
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
            engine = AcquisitionEngine(inbox, root / "state", CountingProvider(), StaticLibrary(), ExplodingCatalog())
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
                root / "inbox", root / "state", provider, StaticLibrary(), catalog, album_delay=0
            )
            await engine.resolve(album[0])
            await engine.resolve(album[0], complete_album=True)
            await asyncio.gather(*list(engine._tasks))
            self.assertEqual(provider.calls, 2)
            self.assertEqual(set(engine.store.snapshot()), {'deezer:1', 'deezer:2'})
            self.assertIn(9, engine._album_done)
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
                root / "inbox", root / "state", provider, StaticLibrary(), catalog, album_delay=0.05
            )
            started = asyncio.get_running_loop().time()
            path = await engine.resolve(album[0], complete_album=True)
            self.assertTrue(path.is_file())
            await asyncio.gather(*list(engine._tasks))
            self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.13)
            self.assertEqual(provider.calls, 3)
            self.assertEqual(set(engine.store.snapshot()), {track.key for track in album})
            self.assertIn(9, engine._album_done)
            self.assertFalse(engine._album_tasks)
            await engine.close()

    async def test_filesystem_provider_acquires_tagged_track_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / "Artist - Song.flac").write_bytes(b"fLaC-owned")
            provider = FilesystemProvider(source)
            engine = AcquisitionEngine(root / "inbox", root / "state", provider, StaticLibrary(), FakeCatalog())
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
                                       StaticLibrary(LocalHit(True, local)), FakeCatalog())
            path = await engine.resolve(Track(artist="A", title="T", deezer_id=1))
            self.assertEqual(path, local)
            self.assertEqual(provider.calls, 0)
            with self.assertRaises(LocalTrackExists):
                engine2 = AcquisitionEngine(root / "inbox2", root / "state2", provider,
                                            StaticLibrary(LocalHit(True, None)), FakeCatalog())
                await engine2.resolve(Track(artist="A", title="T", deezer_id=2))
            await engine.close()
            await engine2.close()

    async def test_no_provider_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(b""),
                                       StaticLibrary(), FakeCatalog())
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
                                       StaticLibrary(), catalog, album_delay=0)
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
                                       StaticLibrary(), FakeCatalog())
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
            engine = AcquisitionEngine(root / "inbox", root / "state", provider, StaticLibrary(), catalog)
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
            engine = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(), StaticLibrary(), FakeCatalog())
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
            engine = AcquisitionEngine(root / "inbox", root / "state", provider, StaticLibrary(), catalog)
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
            first = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog)
            job = first.create_album_job(10)
            done = await self._wait_job(first, job["job_id"])
            self.assertEqual(done["status"], "done")
            await first.close()

            restarted = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog)
            self.assertEqual(restarted.get_album_job(job["job_id"])["status"], "done")
            await restarted.close()

            # Simulate a job interrupted mid-run: it must resume from persisted state.
            restarted._jobs[job["job_id"]]["status"] = "running"
            restarted._jobs[job["job_id"]]["files"] = []
            restarted._save_jobs()
            resumed = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog)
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
            engine = AcquisitionEngine(root / "inbox", root / "state", CountingProvider(), StaticLibrary(), catalog)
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

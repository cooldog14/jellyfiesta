from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import time
import uuid
from typing import Any, Callable

from .catalog import DeezerCatalog
from .library import JellyfinLibrary
from .models import Track
from .providers import AudioProvider, NoopProvider, provider_from_env
from .store import CatalogStore, tag_audio

log = logging.getLogger("jellyfiesta.engine")


class AcquisitionError(RuntimeError):
    pass


class AcquisitionUnavailable(AcquisitionError):
    pass


class LocalTrackExists(AcquisitionError):
    pass


class AcquisitionEngine:
    def __init__(
        self,
        inbox: Path,
        state: Path,
        provider: AudioProvider | None = None,
        library: JellyfinLibrary | None = None,
        catalog: DeezerCatalog | None = None,
        max_concurrent: int = 2,
        album_delay: float = 2.0,
    ):
        self.inbox = Path(inbox)
        self.state = Path(state)
        self.provider = provider or NoopProvider()
        self.library = library or JellyfinLibrary()
        self.catalog = catalog or DeezerCatalog()
        self.store = CatalogStore(self.inbox, self.state)
        self.max_concurrent = max(1, max_concurrent)
        self.album_delay = max(0.0, album_delay)
        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._locks: dict[str, asyncio.Lock] = {}
        self._queue_file = self.state / "queue.json"
        self._pending: dict[str, Track] = {}
        self._tasks: set[asyncio.Task] = set()
        self._album_tasks: dict[int, asyncio.Task] = {}
        self._album_done: set[int] = set()
        self._prepared: dict[str, tuple[float, Track, Path | None]] = {}
        self._album_lock = asyncio.Lock()
        self._jobs_file = self.state / "jobs.json"
        self._jobs: dict[str, dict[str, Any]] = {}
        self._load_queue()
        self._load_jobs()

    @classmethod
    def from_env(cls) -> "AcquisitionEngine":
        inbox = Path(os.getenv("JELLYFIESTA_INBOX", "/music/inbox/jellyfiesta"))
        state = Path(os.getenv("JELLYFIESTA_STATE", "/var/lib/jellyfiesta"))
        provider = provider_from_env()
        library = JellyfinLibrary(
            os.getenv("JELLYFIN_URL"),
            os.getenv("JELLYFIN_API_KEY"),
            os.getenv("JELLYFIN_MUSIC_ROOT", "/music"),
            os.getenv("JELLYFIN_REMOTE_MUSIC_ROOT", "/data/media/music"),
        )
        try:
            album_delay = float(os.getenv("JELLYFIESTA_ALBUM_DELAY", "2"))
        except ValueError:
            album_delay = 2.0
        return cls(inbox, state, provider, library, DeezerCatalog(os.getenv("DEEZER_API_BASE")), album_delay=album_delay)

    def _load_queue(self) -> None:
        if not self._queue_file.exists():
            return
        try:
            payload = json.loads(self._queue_file.read_text())
            for item in payload.get("pending", []):
                track = Track.from_dict(item)
                self._pending[track.key] = track
        except (OSError, ValueError):
            log.warning("queue recovery file is invalid; ignoring")

    def _save_queue(self) -> None:
        tmp = self._queue_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"pending": [t.to_dict() for t in self._pending.values()]}, indent=2))
        os.replace(tmp, self._queue_file)

    def _load_jobs(self) -> None:
        if not self._jobs_file.exists():
            return
        try:
            payload = json.loads(self._jobs_file.read_text())
            jobs = payload.get("jobs", [])
            if not isinstance(jobs, list):
                raise ValueError("jobs is not a list")
            for job in jobs:
                if isinstance(job, dict) and job.get("job_id") and job.get("album_id"):
                    self._jobs[job["job_id"]] = job
        except (OSError, ValueError):
            log.warning("album job recovery file is invalid; ignoring")

    def _save_jobs(self) -> None:
        tmp = self._jobs_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"jobs": list(self._jobs.values())}, indent=2))
        os.replace(tmp, self._jobs_file)

    def _prune_jobs(self) -> None:
        overflow = len(self._jobs) - 200
        if overflow <= 0:
            return
        finished = sorted(
            (job.get("created_at", 0), job_id)
            for job_id, job in self._jobs.items()
            if job.get("status") in ("done", "failed")
        )
        for _, job_id in finished[:overflow]:
            self._jobs.pop(job_id, None)

    async def start(self) -> None:
        """Resume jobs that were pending when the container stopped."""
        for track in list(self._pending.values()):
            self._spawn(track)
        resumed = False
        for job in list(self._jobs.values()):
            if job.get("status") in ("queued", "running"):
                job["status"] = "queued"
                job["updated_at"] = int(time.time())
                resumed = True
                self._spawn_album_job(job["job_id"])
        if resumed:
            self._save_jobs()

    def _spawn(self, track: Track) -> asyncio.Task:
        task = asyncio.create_task(self._resume(track))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _resume(self, track: Track) -> None:
        try:
            await self.resolve(track)
        except AcquisitionError as ex:
            log.info("pending job did not complete for %s: %s", track.key, type(ex).__name__)

    def _spawn_album_job(self, job_id: str) -> asyncio.Task:
        task = asyncio.create_task(self._run_album_job(job_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def get_album_job(self, job_id: str) -> dict[str, Any] | None:
        return self._jobs.get(job_id)

    def create_album_job(self, album_id: int) -> dict[str, Any]:
        album_id = int(album_id)
        if album_id <= 0:
            raise ValueError("album_id must be positive")
        for job in self._jobs.values():
            if job.get("album_id") == album_id and job.get("status") in ("queued", "running"):
                return job
        now = int(time.time())
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id,
            "album_id": album_id,
            "status": "queued",
            "total_tracks": 0,
            "completed_tracks": 0,
            "acquired": [],
            "skipped": [],
            "failed": [],
            "files": [],
            "error": None,
            "created_at": now,
            "updated_at": now,
        }
        self._jobs[job_id] = job
        self._prune_jobs()
        self._save_jobs()
        self._spawn_album_job(job_id)
        return job

    async def _run_album_job(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if not job:
            return

        def progress(completed: int, total: int) -> None:
            job["completed_tracks"] = completed
            job["total_tracks"] = total
            job["updated_at"] = int(time.time())
            self._save_jobs()

        try:
            async with self._album_lock:
                job["status"] = "running"
                job["error"] = None
                job["updated_at"] = int(time.time())
                self._save_jobs()
                result = await self._acquire_album(job["album_id"], progress)
                job["acquired"] = result["acquired"]
                job["skipped"] = result["skipped"]
                job["failed"] = result["failed"]
                job["files"] = [item["path"] for item in result["acquired"]] + [
                    item["path"] for item in result["skipped"] if item.get("path")
                ]
                job["completed_tracks"] = len(result["acquired"]) + len(result["skipped"]) + len(result["failed"])
                job["total_tracks"] = job["total_tracks"] or job["completed_tracks"]
                if result["failed"]:
                    job["status"] = "failed"
                    keys = ", ".join(item["key"] for item in result["failed"][:3])
                    job["error"] = f"{len(result['failed'])} of {job['total_tracks']} tracks failed: {keys}"
                else:
                    job["status"] = "done"
        except asyncio.CancelledError:
            if job.get("status") == "running":
                job["status"] = "queued"
                job["updated_at"] = int(time.time())
                self._save_jobs()
            raise
        except AcquisitionUnavailable as ex:
            job["status"] = "failed"
            job["error"] = str(ex)
        except Exception as ex:
            log.exception("album job %s failed", job_id)
            job["status"] = "failed"
            job["error"] = f"{type(ex).__name__}: {ex}"
        finally:
            if job.get("status") in ("done", "failed"):
                job["updated_at"] = int(time.time())
                self._save_jobs()

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def _metadata(self, track: Track) -> Track:
        if track.deezer_id and (not track.artist or not track.title or not track.album or not track.album_id):
            found = await self.catalog.get_track(track.deezer_id)
            if found:
                return Track(
                    artist=track.artist or found.artist,
                    title=track.title or found.title,
                    album=track.album or found.album,
                    deezer_id=track.deezer_id,
                    album_id=track.album_id or found.album_id,
                    duration=track.duration or found.duration,
                    track_number=track.track_number or found.track_number,
                    year=track.year or found.year,
                )
        return track

    async def prepare(self, track: Track) -> None:
        """Warm the next lookup, never acquire or publish a speculative play."""
        key = track.key
        path = self.store.lookup(track)
        if not path:
            track = await self._metadata(track)
            hit = await self.library.find(track)
            path = hit.path
        if path:
            await asyncio.to_thread(self._warm_file, path)
        if len(self._prepared) >= 64:
            self._prepared.pop(next(iter(self._prepared)))
        self._prepared[key] = (asyncio.get_running_loop().time() + 120, track, path)

    @staticmethod
    def _warm_file(path: Path) -> None:
        with path.open("rb") as audio:
            audio.read(128 * 1024)

    def _schedule_album(self, album_id: int) -> None:
        if album_id in self._album_tasks or album_id in self._album_done:
            return
        task = asyncio.create_task(self._run_album(album_id))
        self._album_tasks[album_id] = task
        self._tasks.add(task)

        def done(completed: asyncio.Task) -> None:
            self._tasks.discard(completed)
            if self._album_tasks.get(album_id) is completed:
                self._album_tasks.pop(album_id, None)

        task.add_done_callback(done)

    async def _run_album(self, album_id: int) -> None:
        try:
            if self.album_delay:
                await asyncio.sleep(self.album_delay)
            result = await self.acquire_album(album_id)
            self._album_done.add(album_id)
            log.info(
                "album %s backfill complete: acquired=%d skipped=%d failed=%d",
                album_id, len(result["acquired"]), len(result["skipped"]), len(result["failed"]),
            )
        except AcquisitionError as ex:
            log.info("album %s backfill unavailable: %s", album_id, type(ex).__name__)
        except Exception:
            log.exception("album %s backfill failed", album_id)

    async def resolve(self, track: Track, *, complete_album: bool = False) -> Path:
        """Return an owned file, or acquire from an authorized provider.

        Local Jellyfin hits are returned without provider work. If Jellyfin
        knows the item but this container cannot see its path, LocalTrackExists
        is raised so callers never re-download an owned recording.
        """
        cached = self.store.lookup(track)
        if cached:
            if complete_album and track.album_id:
                self._schedule_album(track.album_id)
            return cached
        prepared = self._prepared.pop(track.key, None)
        if prepared and prepared[0] > asyncio.get_running_loop().time():
            _, track, path = prepared
            if path and path.is_file():
                return path
        else:
            track = await self._metadata(track)

        # Recheck missing files: a scan or import may have completed since preparation.
        local = await self.library.find(track)
        if local.found:
            if local.path and local.path.is_file():
                return local.path
            raise LocalTrackExists(track.key)

        async with self._lock(track.key):
            cached = self.store.lookup(track)
            if cached:
                return cached
            self._pending[track.key] = track
            self._save_queue()
            try:
                async with self._semaphore:
                    work = self.state / "work" / uuid.uuid4().hex
                    work.mkdir(parents=True, exist_ok=True)
                    try:
                        audio = await self.provider.fetch(track, work)
                        if not audio or not audio.path.is_file() or audio.path.stat().st_size == 0:
                            raise AcquisitionUnavailable("No audio provider is configured or matched this track.")
                        destination = self.store.destination(track, audio.extension)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        if destination.exists():
                            # Never overwrite an existing file; reuse the exact match.
                            if audio.path.stat().st_size == destination.stat().st_size:
                                audio.path.unlink(missing_ok=True)
                            else:
                                raise AcquisitionError("Destination already exists with different content.")
                        else:
                            shutil.move(str(audio.path), str(destination))
                        tag_audio(destination, track)
                        self.store.record(track, destination)
                        if complete_album and track.album_id:
                            self._schedule_album(track.album_id)
                        return destination
                    finally:
                        shutil.rmtree(work, ignore_errors=True)
            finally:
                self._pending.pop(track.key, None)
                self._save_queue()

    async def acquire_permanent(self, track: Track) -> Path:
        return await self.resolve(track)

    async def acquire_album(self, album_id: int) -> dict[str, Any]:
        async with self._album_lock:
            return await self._acquire_album(album_id)

    async def _acquire_album(
        self,
        album_id: int,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        album, tracks = await self.catalog.get_album(album_id)
        if not tracks:
            raise AcquisitionUnavailable("Deezer album metadata is unavailable.")
        if progress:
            progress(0, len(tracks))
        acquired, skipped, failed = [], [], []
        for index, track in enumerate(tracks, 1):
            if index > 1 and self.album_delay and self.store.lookup(track) is None:
                await asyncio.sleep(self.album_delay)
            if track.album_id is None:
                track.album_id = album_id
            was_cached = self.store.lookup(track) is not None
            try:
                path = await self.resolve(track)
                if was_cached or self.store.lookup(track) is None:
                    skipped.append({"key": track.key, "path": str(path)})
                else:
                    acquired.append({"key": track.key, "path": str(path)})
            except LocalTrackExists:
                skipped.append({"key": track.key, "local": True})
            except AcquisitionError as ex:
                failed.append({"key": track.key, "error": type(ex).__name__})
            if progress:
                progress(index, len(tracks))
        return {"album_id": album_id, "acquired": acquired, "skipped": skipped, "failed": failed}

    def queue_status(self) -> dict[str, Any]:
        return {
            "pending": len(self._pending),
            "active_tasks": len(self._tasks),
            "provider": self.provider.name,
            "local_library_configured": self.library.configured,
            "inbox": str(self.inbox),
        }

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

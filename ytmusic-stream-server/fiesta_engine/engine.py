from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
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
from .providers import AudioFile, AudioProvider, NoopProvider, ProgressiveAudio, provider_from_env
from .store import (
    AlbumManifestStore,
    CatalogStore,
    ValidationError,
    publish_file_atomically,
    tag_audio,
    validate_audio_file,
)
from .transfers import LiveTransfer

log = logging.getLogger("jellyfiesta.engine")


class AcquisitionError(RuntimeError):
    pass


class AcquisitionUnavailable(AcquisitionError):
    pass


class LocalTrackExists(AcquisitionError):
    pass


@dataclass(frozen=True)
class TrackStream:
    path: Path | None = None
    live: LiveTransfer | None = None


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


class AcquisitionEngine:
    def __init__(
        self,
        inbox: Path,
        state: Path,
        provider: AudioProvider | None = None,
        library: JellyfinLibrary | None = None,
        catalog: DeezerCatalog | None = None,
        max_playback: int = 4,
        max_background: int = 1,
        album_delay: float = 2.0,
        album_retry_base: float = 5.0,
        stream_grace_seconds: float = 600.0,
        validator: Callable[[Path, Track, int | None], None] = validate_audio_file,
    ):
        self.inbox = Path(inbox)
        self.state = Path(state)
        self.provider = provider or NoopProvider()
        self.library = library or JellyfinLibrary()
        self.catalog = catalog or DeezerCatalog()
        self.max_playback = max(1, max_playback)
        self.max_background = max(1, max_background)
        self.album_delay = max(0.0, album_delay)
        self.album_retry_base = max(0.0, album_retry_base)
        self.stream_grace_seconds = max(0.0, stream_grace_seconds)
        self.validator = validator
        self.store = CatalogStore(self.inbox, self.state)
        self.albums = AlbumManifestStore(self.state, retry_base=self.album_retry_base)
        self._playback_semaphore = asyncio.Semaphore(self.max_playback)
        self._background_semaphore = asyncio.Semaphore(self.max_background)
        self._locks: dict[str, asyncio.Lock] = {}
        self._queue_file = self.state / "queue.json"
        self._pending: dict[str, Track] = {}
        self._tasks: set[asyncio.Task] = set()
        self._album_tasks: dict[int, asyncio.Task] = {}
        self._transfers: dict[str, LiveTransfer] = {}
        self._retired: set[LiveTransfer] = set()
        self._retire_timers: dict[LiveTransfer, asyncio.Task] = {}
        self._transfer_tasks: set[asyncio.Task] = set()
        self._prepared: dict[str, tuple[float, Track, Path | None]] = {}
        self._album_lock = asyncio.Lock()
        self._jobs_file = self.state / "jobs.json"
        self._jobs: dict[str, dict[str, Any]] = {}
        self._load_queue()
        self._load_jobs()
        for directory in (
            self.state / "streams",
            self.state / "work",
            self.inbox / ".jellyfiesta-staging",
        ):
            self._clean_directory(directory)

    @staticmethod
    def _clean_directory(directory: Path) -> None:
        if not directory.is_dir():
            return
        for child in directory.iterdir():
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                pass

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
        try:
            album_retry_base = max(0.0, float(os.getenv("JELLYFIESTA_ALBUM_RETRY_BASE", "5.0")))
        except ValueError:
            album_retry_base = 5.0
        return cls(
            inbox,
            state,
            provider,
            library,
            DeezerCatalog(os.getenv("DEEZER_API_BASE")),
            max_playback=_env_int("JELLYFIESTA_PLAYBACK_CONCURRENCY", 4, 1, 8),
            max_background=_env_int("JELLYFIESTA_BACKGROUND_CONCURRENCY", 1, 1, 4),
            album_delay=album_delay,
            album_retry_base=album_retry_base,
            validator=validate_audio_file,
        )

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
        active_job_albums: set[int] = set()
        for job in list(self._jobs.values()):
            if job.get("status") in ("queued", "running"):
                job["status"] = "queued"
                job["updated_at"] = int(time.time())
                resumed = True
                active_job_albums.add(job["album_id"])
                self._spawn_album_job(job["job_id"])
        if resumed:
            self._save_jobs()
        for album_id, manifest in list(self.albums.snapshot().items()):
            if (
                manifest.get("status") in ("pending", "running", "failed")
                and album_id not in active_job_albums
                and album_id not in self._album_tasks
            ):
                self._schedule_album(album_id)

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
                result = await self._acquire_album(job["album_id"], progress, force=True)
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
        manifest = self.albums.get(album_id)
        if manifest and manifest.get("status") == "done":
            return
        if album_id in self._album_tasks:
            return
        if manifest and manifest.get("status") == "failed":
            self.albums.reset_failed(album_id)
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
            while True:
                result = await self.acquire_album(album_id)
                manifest = self.albums.get(album_id) or {}
                if manifest.get("status") == "done":
                    log.info(
                        "album %s backfill complete: acquired=%d skipped=%d failed=%d",
                        album_id, len(result["acquired"]), len(result["skipped"]), len(result["failed"]),
                    )
                    return
                failed = {
                    key: entry
                    for key, entry in (manifest.get("tracks") or {}).items()
                    if entry.get("status") == "failed"
                }
                if not failed:
                    log.info("album %s backfill incomplete without retryable failures", album_id)
                    return
                if all(int(entry.get("attempts", 0)) >= 3 for entry in failed.values()):
                    log.info("album %s backfill failed after retries", album_id)
                    return
                delay = max(
                    0.0,
                    min(float(entry.get("next_retry_at", 0)) for entry in failed.values()) - time.time(),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        except AcquisitionError as ex:
            log.info("album %s backfill unavailable: %s", album_id, type(ex).__name__)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("album %s backfill failed", album_id)

    async def _publish_validated(
        self,
        track: Track,
        source: Path,
        extension: str,
        source_name: str,
        expected_size: int | None,
    ) -> Path:
        try:
            await asyncio.to_thread(self.validator, source, track, expected_size)
        except ValidationError as ex:
            raise AcquisitionError(f"Invalid audio: {ex}") from ex
        ext = extension if extension.startswith(".") else "." + extension
        work = self.state / "work" / uuid.uuid4().hex
        work.mkdir(parents=True, exist_ok=True)
        try:
            tagged = work / f"tagged{ext}"
            await asyncio.to_thread(shutil.copyfile, source, tagged)
            await asyncio.to_thread(tag_audio, tagged, track)
            try:
                await asyncio.to_thread(self.validator, tagged, track, None)
            except ValidationError as ex:
                raise AcquisitionError(f"Invalid audio: {ex}") from ex
            destination = self.store.destination(track, ext)
            if destination.exists():
                if destination.stat().st_size != tagged.stat().st_size:
                    raise AcquisitionError("Destination already exists with different content.")
            else:
                await asyncio.to_thread(publish_file_atomically, tagged, destination, self.inbox)
            self.store.record(track, destination)
            return destination
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def open_stream(self, track: Track, *, complete_album: bool = False) -> TrackStream:
        cached = self.store.lookup(track)
        if cached:
            if complete_album and track.album_id:
                self._schedule_album(track.album_id)
            return TrackStream(path=cached)
        prepared = self._prepared.pop(track.key, None)
        if prepared and prepared[0] > asyncio.get_running_loop().time():
            _, track, path = prepared
            if path and path.is_file():
                if complete_album and track.album_id:
                    self._schedule_album(track.album_id)
                return TrackStream(path=path)
        else:
            track = await self._metadata(track)

        # Recheck missing files: a scan or import may have completed since preparation.
        local = await self.library.find(track)
        if local.found:
            if local.path and local.path.is_file():
                if complete_album and track.album_id:
                    self._schedule_album(track.album_id)
                return TrackStream(path=local.path)
            raise LocalTrackExists(track.key)

        async with self._lock(track.key):
            cached = self.store.lookup(track)
            if cached:
                if complete_album and track.album_id:
                    self._schedule_album(track.album_id)
                return TrackStream(path=cached)
            local = await self.library.find(track)
            if local.found:
                if local.path and local.path.is_file():
                    if complete_album and track.album_id:
                        self._schedule_album(track.album_id)
                    return TrackStream(path=local.path)
                raise LocalTrackExists(track.key)
            existing = self._transfers.get(track.key)
            if existing is not None:
                if complete_album and track.album_id:
                    self._schedule_album(track.album_id)
                return TrackStream(live=existing)
            return await self._start_transfer_locked(
                track, complete_album=complete_album, background=False
            )

    async def _start_transfer_locked(
        self,
        track: Track,
        *,
        complete_album: bool,
        background: bool,
    ) -> TrackStream:
        workdir = self.state / "work" / uuid.uuid4().hex
        workdir.mkdir(parents=True, exist_ok=True)
        background_held = False
        pending_owned = False
        try:
            if background:
                await self._background_semaphore.acquire()
                background_held = True
            self._pending[track.key] = track
            self._save_queue()
            pending_owned = True
            if background:
                result = await self.provider.open_stream(track, workdir)
            else:
                async with self._playback_semaphore:
                    result = await self.provider.open_stream(track, workdir)
            if result is None:
                raise AcquisitionUnavailable("No audio provider is configured or matched this track.")
            if isinstance(result, AudioFile):
                if not result.path.is_file() or result.path.stat().st_size == 0:
                    raise AcquisitionUnavailable("No audio provider is configured or matched this track.")
                final = await self._publish_validated(
                    track, result.path, result.extension, result.source, expected_size=None
                )
                shutil.rmtree(workdir, ignore_errors=True)
                self._pending.pop(track.key, None)
                self._save_queue()
                pending_owned = False
                if background_held:
                    self._background_semaphore.release()
                    background_held = False
                if complete_album and track.album_id:
                    self._schedule_album(track.album_id)
                return TrackStream(path=final)
            if isinstance(result, ProgressiveAudio):
                scratch = (
                    self.state / "streams" / f"{hashlib.sha256(track.key.encode()).hexdigest()}.part"
                )
                scratch.parent.mkdir(parents=True, exist_ok=True)
                live = LiveTransfer(
                    track.key, scratch, result.extension, result.source, result.content_length
                )
                self._transfers[track.key] = live
                task = asyncio.create_task(
                    self._run_transfer(
                        track,
                        result,
                        live,
                        workdir,
                        complete_album=complete_album,
                        release_background=background_held,
                    )
                )
                self._transfer_tasks.add(task)
                task.add_done_callback(self._transfer_tasks.discard)
                background_held = False
                pending_owned = False
                return TrackStream(live=live)
            raise AcquisitionUnavailable("No audio provider is configured or matched this track.")
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            if pending_owned:
                self._pending.pop(track.key, None)
                self._save_queue()
            if background_held:
                self._background_semaphore.release()
            raise

    async def _run_transfer(
        self,
        track: Track,
        audio: ProgressiveAudio,
        live: LiveTransfer,
        workdir: Path,
        *,
        complete_album: bool,
        release_background: bool = False,
    ) -> None:
        scratch = live.scratch_path
        try:
            scratch.parent.mkdir(parents=True, exist_ok=True)
            with scratch.open("wb") as out_handle:
                async for chunk in audio:
                    if not chunk:
                        continue
                    if live.content_length is not None and live.committed + len(chunk) > live.content_length:
                        raise ValidationError("audio stream exceeded content_length")
                    await asyncio.to_thread(out_handle.write, chunk)
                    await asyncio.to_thread(out_handle.flush)
                    await live.commit(len(chunk))
                await asyncio.to_thread(out_handle.flush)
            if live.content_length is not None and live.committed != live.content_length:
                raise ValidationError("audio stream ended before content_length")
            if live.committed == 0:
                raise ValidationError("empty audio stream")
            final = await self._publish_validated(
                track, scratch, audio.extension, audio.source, expected_size=live.content_length
            )
            await live.finish(final)
            if complete_album and track.album_id:
                self._schedule_album(track.album_id)
        except asyncio.CancelledError as ex:
            await live.fail(ex)
            raise
        except Exception as ex:
            log.info("stream transfer failed for %s: %s", track.key, type(ex).__name__)
            await live.fail(ex)
        finally:
            try:
                await audio.aclose()
            except Exception:
                pass
            if release_background:
                self._background_semaphore.release()
            shutil.rmtree(workdir, ignore_errors=True)
            self._pending.pop(track.key, None)
            self._save_queue()
            if self._transfers.get(track.key) is live:
                self._transfers.pop(track.key, None)
            self._retire_transfer(live)

    def _retire_transfer(self, live: LiveTransfer) -> None:
        self._retired.add(live)
        if not live.finished:
            return
        if live.readers > 0:
            return
        if live.error is not None:
            self._cleanup_live(live)
            return
        self._schedule_retire_cleanup(live)

    def _schedule_retire_cleanup(self, live: LiveTransfer) -> None:
        existing = self._retire_timers.get(live)
        if existing is not None and not existing.done():
            return

        async def cleanup_after_grace() -> None:
            try:
                await asyncio.sleep(self.stream_grace_seconds)
            finally:
                self._retire_timers.pop(live, None)
            if live in self._retired and live.readers == 0:
                self._cleanup_live(live)

        self._retire_timers[live] = asyncio.create_task(cleanup_after_grace())

    def _cleanup_live(self, live: LiveTransfer) -> None:
        self._retired.discard(live)
        try:
            live.scratch_path.unlink(missing_ok=True)
        except OSError:
            pass
        timer = self._retire_timers.pop(live, None)
        if timer is not None and not timer.done():
            timer.cancel()

    async def resolve(self, track: Track, *, complete_album: bool = False) -> Path:
        """Return an owned file, or acquire from an authorized provider.

        Local Jellyfin hits are returned without provider work. If Jellyfin
        knows the item but this container cannot see its path, LocalTrackExists
        is raised so callers never re-download an owned recording.
        """
        stream = await self.open_stream(track, complete_album=complete_album)
        if stream.path is not None:
            return stream.path
        live = stream.live
        await live.wait_finished()
        if live.error is not None:
            raise AcquisitionError(f"Track acquisition failed: {type(live.error).__name__}") from live.error
        if live.final_path is None:
            raise AcquisitionError("Track acquisition finished without a published file.")
        return live.final_path

    async def acquire_permanent(self, track: Track) -> Path:
        return await self.resolve(track)

    async def _acquire_for_album(self, track: Track) -> Path:
        cached = self.store.lookup(track)
        if cached:
            return cached
        local = await self.library.find(track)
        if local.found:
            if local.path and local.path.is_file():
                return local.path
            raise LocalTrackExists(track.key)
        async with self._lock(track.key):
            cached = self.store.lookup(track)
            if cached:
                return cached
            live = self._transfers.get(track.key)
            if live is not None:
                stream = TrackStream(live=live)
            else:
                stream = await self._start_transfer_locked(
                    track, complete_album=False, background=True
                )
        if stream.path is not None:
            return stream.path
        live = stream.live
        await live.wait_finished()
        if live.error is not None:
            raise AcquisitionError(f"Track acquisition failed: {type(live.error).__name__}") from live.error
        if live.final_path is None:
            raise AcquisitionError("Track acquisition finished without a published file.")
        return live.final_path

    async def acquire_album(self, album_id: int, *, force: bool = False) -> dict[str, Any]:
        async with self._album_lock:
            return await self._acquire_album(album_id, force=force)

    async def _acquire_album(
        self,
        album_id: int,
        progress: Callable[[int, int], None] | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        album, tracks = await self.catalog.get_album(album_id)
        if not tracks:
            raise AcquisitionUnavailable("Deezer album metadata is unavailable.")
        self.albums.ensure(album_id, tracks)
        if force:
            self.albums.reset_failed(album_id)
        self.albums.mark_running(album_id)
        if progress:
            progress(0, len(tracks))
        acquired, skipped, failed = [], [], []
        for index, track in enumerate(tracks, 1):
            if track.album_id is None:
                track.album_id = album_id
            manifest = self.albums.get(album_id) or {}
            entry = (manifest.get("tracks") or {}).get(track.key) or {}
            if entry.get("status") == "done":
                if entry.get("local"):
                    skipped.append({"key": track.key, "local": True})
                    if progress:
                        progress(index, len(tracks))
                    continue
                raw_path = entry.get("path")
                if raw_path and Path(raw_path).is_file():
                    skipped.append({"key": track.key, "path": raw_path})
                    if progress:
                        progress(index, len(tracks))
                    continue
                self.albums.mark_track(album_id, track.key, "pending")
            cached = self.store.lookup(track)
            if cached:
                self.albums.mark_track(album_id, track.key, "done", path=cached)
                skipped.append({"key": track.key, "path": str(cached)})
                if progress:
                    progress(index, len(tracks))
                continue
            hit = await self.library.find(track)
            if hit.found:
                if hit.path and hit.path.is_file():
                    self.albums.mark_track(album_id, track.key, "done", path=hit.path)
                    skipped.append({"key": track.key, "path": str(hit.path)})
                else:
                    self.albums.mark_track(album_id, track.key, "done", local=True)
                    skipped.append({"key": track.key, "local": True})
                if progress:
                    progress(index, len(tracks))
                continue
            if index > 1 and self.album_delay:
                await asyncio.sleep(self.album_delay)
            try:
                path = await self._acquire_for_album(track)
                self.albums.mark_track(album_id, track.key, "done", path=path)
                acquired.append({"key": track.key, "path": str(path)})
            except LocalTrackExists:
                self.albums.mark_track(album_id, track.key, "done", local=True)
                skipped.append({"key": track.key, "local": True})
            except (AcquisitionError, ValidationError) as ex:
                self.albums.mark_failed_attempt(album_id, track.key, str(ex), time.time())
                failed.append({"key": track.key, "error": type(ex).__name__})
            if progress:
                progress(index, len(tracks))
        manifest = self.albums.get(album_id) or {}
        entries = list((manifest.get("tracks") or {}).values())
        album_status = "done" if entries and all(e.get("status") == "done" for e in entries) else "failed"
        self.albums.set_status(album_id, album_status)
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
        for live in list(self._transfers.values()):
            await live.fail(asyncio.CancelledError())
        timers = list(self._retire_timers.values())
        tasks = list(self._tasks) + list(self._transfer_tasks) + timers
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for live in list(self._retired):
            self._cleanup_live(live)
        for live in list(self._transfers.values()):
            try:
                live.scratch_path.unlink(missing_ok=True)
            except OSError:
                pass

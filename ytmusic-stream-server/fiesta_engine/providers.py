from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import importlib
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Any
from urllib.parse import urlparse

import httpx

from .models import Track, normalize
from .store import AUDIO_EXTENSIONS

log = logging.getLogger("jellyfiesta.providers")


@dataclass(frozen=True)
class AudioFile:
    path: Path
    extension: str
    source: str


class ProgressiveAudio:
    """An in-progress decrypted audio stream with an explicit cleanup hook."""

    def __init__(
        self,
        extension: str,
        source: str,
        content_length: int | None,
        iterator,
        close,
    ):
        self.extension = extension
        self.source = source
        self.content_length = content_length
        self._iterator = iterator
        self._close = close
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._close()


class AudioProvider(ABC):
    name = "none"

    @abstractmethod
    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        raise NotImplementedError

    async def open_stream(self, track: Track, workdir: Path) -> AudioFile | ProgressiveAudio | None:
        return await self.fetch(track, workdir)


class NoopProvider(AudioProvider):
    name = "none"

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        return None


class ExternalProvider(AudioProvider):
    """Explicit extension point for a separately supplied backend.

    A provider can implement AudioProvider and be selected with
    ACQUISITION_EXTERNAL_PROVIDER=module:factory. With no implementation
    configured this provider is an explicit no-op.
    """

    name = "external-no-op"

    def __init__(self, implementation: AudioProvider | None = None, configured_spec: str = ""):
        self.implementation = implementation
        self.configured_spec = configured_spec
        self.name = implementation.name if implementation is not None else "external-no-op"

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        if self.implementation is None:
            if self.configured_spec:
                log.warning("external acquisition provider is unavailable: %s", self.configured_spec)
            return None
        return await self.implementation.fetch(track, workdir)


class FilesystemProvider(AudioProvider):
    """Match an authorized collection already mounted in the engine container."""

    name = "filesystem"

    def __init__(self, root: Path):
        self.root = root
        self._index: dict[str, Path] | None = None

    def _keys(self, track: Track) -> set[str]:
        keys = set()
        artist, title = normalize(track.artist), normalize(track.title)
        if track.deezer_id:
            keys.add(str(int(track.deezer_id)))
        if title:
            keys.add(title)
            if artist:
                keys.add(f"{artist} {title}")
                keys.add(f"{title} {artist}")
        return keys

    def _build_index(self) -> dict[str, Path]:
        index: dict[str, Path] = {}
        if not self.root.is_dir():
            return index
        for path in self.root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            stem = normalize(path.stem)
            for key in (stem, normalize(path.parent.name + " " + path.stem)):
                if key:
                    index.setdefault(key, path)
        return index

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        if self._index is None:
            self._index = self._build_index()
        for key in self._keys(track):
            path = self._index.get(key)
            if path and path.is_file():
                dest = workdir / f"source{path.suffix.lower()}"
                shutil.copyfile(path, dest)
                return AudioFile(dest, path.suffix.lower(), self.name)
        return None


class ManifestProvider(AudioProvider):
    """Authorized files/HTTPS sources listed explicitly in a local JSON manifest.

    Accepted entry: {"deezer:123": {"path": "/mounted/file.flac"}} or
                    {"deezer:123": {"url": "https://allowed.example/file.flac"}}.
    URL downloads require ACQUISITION_HOSTS and HTTPS; the engine does not
    fetch arbitrary catalog URLs.
    """

    name = "manifest"

    def __init__(self, manifest: Path, allowed_hosts: set[str] | None = None, timeout: float = 60.0):
        self.manifest = manifest
        self.allowed_hosts = allowed_hosts or set()
        self.timeout = timeout
        self._entries: dict[str, dict[str, Any]] | None = None

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._entries is not None:
            return self._entries
        try:
            payload = json.loads(self.manifest.read_text())
            raw = payload.get("tracks", payload) if isinstance(payload, dict) else {}
            self._entries = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self._entries = {}
        return self._entries

    def _keys(self, track: Track) -> list[str]:
        keys = [track.key]
        artist, title = normalize(track.artist), normalize(track.title)
        if artist and title:
            keys.extend([f"{artist}|{title}", f"{artist} {title}"])
        if track.deezer_id:
            keys.append(str(int(track.deezer_id)))
        return keys

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        entries = self._load()
        for key in self._keys(track):
            entry = entries.get(key)
            if not entry:
                continue
            local = entry.get("path")
            if isinstance(local, str) and Path(local).is_file():
                source = Path(local)
                dest = workdir / f"manifest{source.suffix.lower()}"
                shutil.copyfile(source, dest)
                return AudioFile(dest, source.suffix.lower(), self.name)
            url = entry.get("url")
            if not isinstance(url, str):
                continue
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.hostname not in self.allowed_hosts:
                log.warning("manifest URL rejected (HTTPS host allowlist required)")
                continue
            dest = workdir / ("manifest" + (Path(parsed.path).suffix.lower() or ".flac"))
            total = 0
            try:
                async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        ctype = response.headers.get("content-type", "")
                        if not (ctype.startswith("audio/") or ctype == "application/octet-stream"):
                            log.warning("manifest response is not audio: %s", ctype)
                            continue
                        with dest.open("wb") as out:
                            async for chunk in response.aiter_bytes():
                                total += len(chunk)
                                if total > 500 * 1024 * 1024:
                                    raise ValueError("download exceeds 500 MiB")
                                out.write(chunk)
            except (httpx.HTTPError, OSError, ValueError) as ex:
                log.info("manifest fetch failed: %s", type(ex).__name__)
                try:
                    dest.unlink()
                except OSError:
                    pass
                continue
            if total:
                return AudioFile(dest, dest.suffix, self.name)
        return None


def provider_from_env() -> AudioProvider:
    source = os.getenv("ACQUISITION_SOURCE_DIR")
    manifest = os.getenv("ACQUISITION_MANIFEST")
    external_spec = os.getenv("ACQUISITION_EXTERNAL_PROVIDER", "").strip()
    deezer_arl = os.getenv("DEEZER_ARL", "").strip()
    qobuz_token = os.getenv("QOBUZ_USER_AUTH_TOKEN", "").strip()
    qobuz_user = os.getenv("QOBUZ_USER_ID", "").strip()
    providers: list[AudioProvider] = []
    if source:
        providers.append(FilesystemProvider(Path(source)))
    if manifest:
        hosts = {h.strip().lower() for h in os.getenv("ACQUISITION_HOSTS", "").split(",") if h.strip()}
        providers.append(ManifestProvider(Path(manifest), hosts))
    if external_spec:
        providers.append(_load_external_provider(external_spec))
    if qobuz_token and qobuz_user:
        from .qobuz import QobuzProvider
        try:
            providers.append(QobuzProvider(
                qobuz_token,
                qobuz_user,
                os.getenv("QOBUZ_QUALITY", "FLAC_24_HIGH"),
                os.getenv("QOBUZ_APP_ID", "").strip(),
                os.getenv("QOBUZ_APP_SECRET", "").strip(),
            ))
        except ValueError as ex:
            log.warning("qobuz acquisition provider disabled: %s", ex)
    elif qobuz_token or qobuz_user:
        log.warning("qobuz acquisition provider requires QOBUZ_USER_AUTH_TOKEN and QOBUZ_USER_ID")
    if deezer_arl:
        from .deezer import DeezerProvider
        providers.append(DeezerProvider(deezer_arl, os.getenv("DEEZER_QUALITY", "FLAC")))
    if len(providers) == 1:
        return providers[0]
    if providers:
        return CompositeProvider(providers)
    return NoopProvider()


def _load_external_provider(spec: str) -> AudioProvider:
    """Load an explicitly configured authorized provider factory.

    The factory takes no arguments and must return an AudioProvider. Failure
    is fail-closed: the engine keeps running with an explicit no-op provider
    so playback can fall back to YouTube without downloading anything.
    """
    module_name, separator, factory_name = spec.partition(":")
    if not module_name or not factory_name:
        log.warning("ACQUISITION_EXTERNAL_PROVIDER must be module:factory")
        return ExternalProvider(configured_spec=spec)
    try:
        module = importlib.import_module(module_name)
        factory = getattr(module, factory_name)
        implementation = factory()
        if not isinstance(implementation, AudioProvider):
            raise TypeError("external provider factory did not return AudioProvider")
        log.info("external acquisition provider loaded: %s", implementation.name)
        return ExternalProvider(implementation, configured_spec=spec)
    except Exception as ex:
        log.warning("external acquisition provider failed to load (%s); staying no-op", type(ex).__name__)
        return ExternalProvider(configured_spec=spec)


class CompositeProvider(AudioProvider):
    def __init__(self, providers: list[AudioProvider]):
        self.providers = providers
        self.name = "+".join(p.name for p in providers)

    async def fetch(self, track: Track, workdir: Path) -> AudioFile | None:
        for provider in self.providers:
            result = await provider.fetch(track, workdir)
            if result:
                return result
        return None

    async def open_stream(self, track: Track, workdir: Path) -> AudioFile | ProgressiveAudio | None:
        for provider in self.providers:
            result = await provider.open_stream(track, workdir)
            if result is not None:
                return result
        return None

from __future__ import annotations

import asyncio
from pathlib import Path


class TransferError(RuntimeError):
    pass


def _read_exact(path: Path, offset: int, length: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(offset)
        chunks = []
        remaining = length
        while remaining > 0:
            chunk = handle.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    return b"".join(chunks)


class LiveTransfer:
    """Tracks bytes that are already flushed to the scratch file for readers."""

    def __init__(
        self,
        key: str,
        scratch_path: Path,
        extension: str,
        source: str,
        content_length: int | None,
    ):
        self._key = key
        self._scratch_path = Path(scratch_path)
        self._extension = extension
        self._source = source
        self._content_length = content_length
        self._committed = 0
        self._finished = False
        self._error: BaseException | None = None
        self._final_path: Path | None = None
        self._readers = 0
        self._condition = asyncio.Condition()

    @property
    def key(self) -> str:
        return self._key

    @property
    def scratch_path(self) -> Path:
        return self._scratch_path

    @property
    def extension(self) -> str:
        return self._extension

    @property
    def source(self) -> str:
        return self._source

    @property
    def content_length(self) -> int | None:
        return self._content_length

    @property
    def committed(self) -> int:
        return self._committed

    @property
    def error(self) -> BaseException | None:
        return self._error

    @property
    def final_path(self) -> Path | None:
        return self._final_path

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def readers(self) -> int:
        return self._readers

    async def commit(self, byte_count: int) -> None:
        async with self._condition:
            self._committed += byte_count
            self._condition.notify_all()

    async def finish(self, final_path: Path) -> None:
        async with self._condition:
            self._final_path = Path(final_path)
            self._finished = True
            self._condition.notify_all()

    async def fail(self, error: BaseException) -> None:
        async with self._condition:
            if self._error is None:
                self._error = error
            self._finished = True
            self._condition.notify_all()

    async def wait_finished(self) -> None:
        async with self._condition:
            while not self._finished:
                await self._condition.wait()

    async def read(self, offset: int, max_bytes: int = 65536) -> bytes:
        async with self._condition:
            while True:
                if self._error is not None:
                    raise TransferError(str(self._error)) from self._error
                if self._finished:
                    if self._committed <= offset:
                        return b""
                    break
                if self._committed > offset:
                    break
                await self._condition.wait()
            length = min(max_bytes, self._committed - offset)
            path = self._scratch_path
        data = await asyncio.to_thread(_read_exact, path, offset, length)
        if len(data) < length:
            raise TransferError("scratch shorter than committed offset")
        return data

    def open_reader(self) -> None:
        self._readers += 1

    def close_reader(self) -> None:
        if self._readers > 0:
            self._readers -= 1

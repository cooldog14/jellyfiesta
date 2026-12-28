from __future__ import annotations

import asyncio
from collections.abc import Callable
import mimetypes
from pathlib import Path
import re

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from .transfers import LiveTransfer, TransferError

for _ext, _type in (
    (".flac", "audio/flac"),
    (".mp3", "audio/mpeg"),
    (".m4a", "audio/mp4"),
    (".opus", "audio/opus"),
    (".ogg", "audio/ogg"),
    (".wav", "audio/wav"),
    (".aac", "audio/aac"),
    (".webm", "audio/webm"),
):
    mimetypes.add_type(_type, _ext)

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_range(value: str | None, size: int):
    if not value:
        return None
    if "," in value:
        return "invalid"
    match = _RANGE.match(value.strip())
    if not match:
        return "invalid"
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return "invalid"
    if start_s:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    else:
        length = int(end_s)
        if length <= 0:
            return "invalid"
        start = max(0, size - length)
        end = size - 1
    if start >= size or end < start:
        return "invalid"
    return start, min(end, size - 1)


async def file_response(request: Request, path: Path, media_type: str | None = None) -> Response:
    path = Path(path)
    size = path.stat().st_size
    media_type = media_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    parsed = _parse_range(request.headers.get("range"), size)
    if parsed == "invalid":
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})

    start, end = parsed if parsed else (0, size - 1)
    status = 206 if parsed else 200
    length = max(0, end - start + 1)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Type": media_type,
    }
    if parsed:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)

    async def body():
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = await asyncio.to_thread(handle.read, min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(body(), status_code=status, headers=headers)


async def progressive_response(
    request: Request,
    transfer: LiveTransfer,
    on_reader_closed: Callable[[LiveTransfer], None] | None = None,
) -> Response:
    size = transfer.content_length
    if not isinstance(size, int) or size <= 0:
        await transfer.wait_finished()
        if transfer.error is not None or transfer.final_path is None:
            raise HTTPException(status_code=502, detail="Audio transfer failed")
        return await file_response(request, transfer.final_path)

    media_type = mimetypes.guess_type("x" + transfer.extension)[0] or "application/octet-stream"
    if request.method == "HEAD":
        return Response(
            status_code=200,
            headers={
                "Content-Type": media_type,
                "Content-Length": str(size),
                "Accept-Ranges": "bytes",
            },
        )

    parsed = _parse_range(request.headers.get("range"), size)
    if parsed == "invalid":
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    if parsed is not None and parsed != (0, size - 1):
        await transfer.wait_finished()
        if transfer.error is not None or transfer.final_path is None:
            raise HTTPException(status_code=502, detail="Audio transfer failed")
        return await file_response(request, transfer.final_path)

    status = 206 if parsed else 200
    headers = {
        "Content-Type": media_type,
        "Content-Length": str(size),
        "Accept-Ranges": "bytes",
    }
    if parsed:
        headers["Content-Range"] = f"bytes 0-{size - 1}/{size}"

    transfer.open_reader()

    async def body():
        offset = 0
        try:
            while offset < size:
                chunk = await transfer.read(offset, 64 * 1024)
                if not chunk:
                    raise TransferError("transfer ended before content_length")
                offset += len(chunk)
                yield chunk
        finally:
            transfer.close_reader()
            if on_reader_closed is not None:
                on_reader_closed(transfer)

    return StreamingResponse(body(), status_code=status, headers=headers)

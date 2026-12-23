from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path
import re

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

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

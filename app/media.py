"""Extract bounded still frames from Telegram video attachments."""
from __future__ import annotations

import asyncio
import struct
import tempfile
from pathlib import Path

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _video_format(data: bytes) -> str:
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[4:8] == b"ftyp":
        return "mov"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska"
    raise ValueError("unsupported clip format")


def _png_frames(data: bytearray, max_frames: int) -> list[bytes]:
    frames: list[bytes] = []
    offset = 0
    while offset < len(data):
        start = offset
        if len(frames) >= max_frames or not data.startswith(_PNG_SIGNATURE, start):
            raise ValueError("invalid frame output")
        offset += len(_PNG_SIGNATURE)
        while offset + 12 <= len(data):
            length = struct.unpack_from(">I", data, offset)[0]
            chunk = data[offset + 4:offset + 8]
            offset += length + 12
            if offset > len(data):
                raise ValueError("truncated frame output")
            if chunk == b"IEND" and length == 0:
                frames.append(bytes(memoryview(data)[start:offset]))
                break
        else:
            raise ValueError("truncated frame output")
    return frames


async def extract_video_frames(
    ffmpeg_path: str, data: bytes, *, max_frames: int, max_bytes: int,
) -> list[bytes]:
    """Decode the first frame and sample once per second from a short, bounded window."""
    if max_frames <= 0 or max_bytes <= 0:
        return []
    video_format = _video_format(data)
    format_options = ("-enable_drefs", "0") if video_format == "mov" else ()
    # A seekable input also supports MP4 with metadata at the end of the file.
    with tempfile.TemporaryDirectory(prefix="nervipulsa-media-") as directory:
        path = Path(directory) / "clip"
        writing = asyncio.create_task(asyncio.to_thread(path.write_bytes, data))
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            await writing
            raise
        async with asyncio.timeout(10):
            process = await asyncio.create_subprocess_exec(
                ffmpeg_path, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-max_alloc", "67108864", "-filter_threads", "1", "-threads", "1",
                "-max_pixels", "16777216",
                "-protocol_whitelist", "file,pipe", "-f", video_format,
                *format_options, "-t", "12", "-i", str(path),
                "-map", "0:v:0", "-an", "-sn", "-dn",
                "-vf", r"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,1),"
                       "scale=w='min(512,iw)':h='min(512,ih)':force_original_aspect_ratio=decrease",
                "-fps_mode", "vfr", "-frames:v", str(max_frames), "-threads", "1",
                "-c:v", "png", "-f", "image2pipe", "pipe:1",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            assert process.stdout is not None
            output = bytearray()
            try:
                while chunk := await process.stdout.read(min(65536, max_bytes - len(output) + 1)):
                    if len(output) + len(chunk) > max_bytes:
                        raise ValueError("frame byte limit exceeded")
                    output.extend(chunk)
                if await process.wait() != 0:
                    raise ValueError("clip decoding failed")
            except BaseException:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await process.communicate()
                raise
    return _png_frames(output, max_frames)

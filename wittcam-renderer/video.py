"""Encode numbered photos as H.264 and count the frames that decode again."""

from __future__ import annotations

import asyncio
from pathlib import Path

FPS_CHOICES = (4, 12)
_STDERR_LIMIT = 2000
# The HP10 takes 1600x1200 photos. This only stops an absurd image from using all memory.
_MAX_PIXELS = 8_000_000


class RenderError(RuntimeError):
    """FFmpeg could not make a video that decodes to every photo."""


async def _ffmpeg(arguments: list[str], operation: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", *arguments,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await process.communicate()
    finally:
        # A cancelled or timed-out job must not leave its encoder running.
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        detail = stderr.decode(errors="replace").strip()[-_STDERR_LIMIT:]
        raise RenderError(f"ffmpeg {operation} failed ({process.returncode}): {detail}")
    return stdout


async def encode(
    folder: Path, output: Path, fps: int, max_output_bytes: int, threads: int
) -> None:
    """Encode folder/00000000.jpg, 00000001.jpg, ... in order, one video frame per photo."""
    await _ffmpeg(
        ["-y", "-threads", str(threads), "-max_pixels", str(_MAX_PIXELS),
         "-protocol_whitelist", "file", "-f", "image2", "-framerate", str(fps),
         "-start_number", "0", "-c:v", "mjpeg", "-i", str(folder / "%08d.jpg"),
         "-vf", "scale=1600:1200:force_original_aspect_ratio=decrease:force_divisible_by=2,"
         "pad=1600:1200:(ow-iw)/2:(oh-ih)/2,setsar=1",
         "-c:v", "libx264", "-preset", "veryfast", "-threads", str(threads),
         "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         "-fs", str(max_output_bytes), "-f", "mp4", str(output)],
        "encode",
    )
    # -fs saves disk space on a long video, but some FFmpeg versions write the last frames anyway.
    if output.stat().st_size > max_output_bytes:
        raise RenderError(f"the video is larger than {max_output_bytes} bytes")


async def decoded_frames(video: Path, threads: int) -> int:
    """Decode the whole video and return how many frames came out."""
    progress = await _ffmpeg(
        ["-threads", str(threads), "-i", str(video), "-map", "0:v:0",
         "-progress", "pipe:1", "-stats_period", "60", "-f", "null", "-"],
        "verification",
    )
    counts = [line.removeprefix(b"frame=") for line in progress.splitlines()
              if line.startswith(b"frame=")]
    return int(counts[-1]) if counts else 0

"""Local HTTP interface for the Ecowitt HP10 camera."""

import asyncio
import json
from io import BytesIO
import re
import time

import aiohttp
from PIL import Image

IMAGE_LEVEL_FIELDS = ("brightness", "contrast", "saturation")
RESOLUTION_LABELS = {
    13: "UXGA (1600×1200)",
    12: "SXGA (1280×1024)",
    10: "XGA (1024×768)",
    9: "SVGA (800×600)",
    8: "VGA (640×480)",
    6: "CIF (400×296)",
    5: "QVGA (320×240)",
    3: "HQVGA (240×176)",
    1: "QQVGA (160×120)",
}
_SETTING_CODES = {
    **{field: ("-2", "-1", "0", "1", "2") for field in IMAGE_LEVEL_FIELDS},
    "h_mirror": ("0", "1"),
    "v_flip": ("0", "1"),
    "resolution": tuple(map(str, RESOLUTION_LABELS)),
}
MAX_FRAME = 8 * 1024 * 1024


class CameraError(Exception):
    """The camera did not provide a usable response."""


class InvalidJpeg(CameraError):
    """The camera responded with an invalid frame."""


def _check_jpeg(data: bytes) -> None:
    # Validate once, before the same frame reaches viewers and the archive.
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            if image.width * image.height > 1600 * 1200:
                raise InvalidJpeg("Camera frame exceeds the HP10 resolution limit")
            image.load()
    except (OSError, Image.DecompressionBombError) as err:
        raise InvalidJpeg("Camera returned an unreadable JPEG") from err


class WittcamClient:
    def __init__(self, session, host):
        self.session = session
        self.origin = f"http://{host}"
        self._camera_lock = asyncio.Lock()
        self._snapshot_task = None
        self._frame = None
        self._frame_time = 0

    async def _request(self, method, path, **kwargs):
        try:
            async with self.session.request(
                method,
                self.origin + path,
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=False,
                **kwargs,
            ) as response:
                if response.status != 200:
                    raise CameraError(
                        f"Camera request {path} returned HTTP {response.status}"
                    )
                if path == "/capture":
                    if response.content_type != "image/jpeg":
                        raise InvalidJpeg("Camera did not return a JPEG")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data) > MAX_FRAME:
                            raise InvalidJpeg("Camera frame is too large")
                    data = bytes(data)
                    if not data.startswith(b"\xff\xd8") or not data.endswith(
                        b"\xff\xd9"
                    ):
                        raise InvalidJpeg("Invalid or incomplete camera JPEG")
                    await asyncio.to_thread(_check_jpeg, data)
                    return data
                data = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    data.extend(chunk)
                    if len(data) > 65536:
                        raise CameraError("Camera response is too large")
                if method == "POST":
                    return None
                result = json.loads(data)
                if not isinstance(result, dict):
                    raise CameraError("Camera returned an invalid response")
                return result
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise CameraError(
                f"Camera request {path} failed ({type(err).__name__})"
            ) from err

    async def async_mac(self):
        async with self._camera_lock:
            data = await self._request("GET", "/get_ws_settings")
        mac = str(data.get("sta_mac", "")).replace("-", ":").lower()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
            raise CameraError("Camera did not report a valid station MAC")
        return mac

    async def async_settings(self):
        async with self._camera_lock:
            return await self._async_read_settings()

    async def _async_read_settings(self):
        data = await self._request("GET", "/get_video_info")
        result = {}
        for field, allowed in _SETTING_CODES.items():
            code = str(data.get(field))
            if code in allowed:
                result[field] = int(code)
        return result

    async def async_set(self, field, value):
        code = str(value)
        if (
            not isinstance(field, str)
            or type(value) is not int
            or code not in _SETTING_CODES.get(field, ())
        ):
            raise ValueError("Invalid camera setting")
        async with self._camera_lock:
            self._frame = None
            # A lost acknowledgement does not mean the camera rejected the write.
            try:
                await self._request("POST", "/set_video_info", json={field: code})
            except CameraError:
                pass
            actual = await self._async_read_settings()
            if field not in actual:
                raise CameraError(
                    f"Camera did not report a supported value for {field}"
                )
            if actual[field] != value:
                raise CameraError(
                    f"Camera did not apply {field}; actual value is {actual[field]}"
                )
            return actual

    async def _capture(self):
        async with self._camera_lock:
            self._frame = None
            frame = await self._request("GET", "/capture")
            self._frame = frame
            self._frame_time = time.monotonic()
            return frame

    async def async_snapshot(self):
        if self._frame is not None and time.monotonic() - self._frame_time < 10:
            return self._frame
        if self._snapshot_task is None or self._snapshot_task.done():
            self._snapshot_task = asyncio.create_task(self._capture())
            self._snapshot_task.add_done_callback(_observe_snapshot)
        return await asyncio.shield(self._snapshot_task)

    async def finish_snapshot(self):
        if self._snapshot_task is not None:
            await asyncio.gather(self._snapshot_task, return_exceptions=True)


def _observe_snapshot(task: asyncio.Task) -> None:
    # A preview can disconnect while a shared capture is still running.
    if not task.cancelled():
        task.exception()

"""Render one WittCam time-lapse at a time from photos that the WittCam app sends.

The app on Home Assistant Green owns the photos, the queue and the published videos. This
service keeps nothing: a job lives in scratch space until the app deletes it, stops asking
about it, or the service restarts. The app then sends the job again.

PUT    /v1/jobs/{job}/{attempt}         manifest and photos; 202 once all of them arrived
GET    /v1/jobs/{job}/{attempt}         state, and the result's size, SHA-256 and frame count
GET    /v1/jobs/{job}/{attempt}/result  the video
DELETE /v1/jobs/{job}/{attempt}         stop the job if it runs, and forget it

The PUT body is a four-byte big-endian length, that many bytes of JSON manifest, and then the
photos back to back in playback order.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import ssl
import tempfile
from time import monotonic

from aiohttp import ClientError, StreamReader, web

import video

_LOGGER = logging.getLogger(__name__)

MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 2 * 1024**2
MAX_PHOTOS = 366 * 288  # A year of five-minute slots.
MAX_PHOTO_BYTES = 8 * 1024**2


@dataclass(frozen=True)
class Settings:
    scratch: Path
    max_job_bytes: int = 12 * 1024**3
    max_output_bytes: int = 3 * 1024**3
    threads: int = 4
    upload_idle_seconds: float = 60
    upload_seconds: float = 2 * 3600
    minimum_render_seconds: float = 15 * 60
    render_seconds_per_photo: float = 0.5
    # The app asks every few seconds. After this long it has forgotten the job.
    silent_seconds: float = 3600

    @classmethod
    def from_environment(cls) -> Settings:
        names = ("max_job_bytes", "max_output_bytes", "threads")
        given = {name: int(os.environ[name.upper()]) for name in names if name.upper() in os.environ}
        return cls(Path(os.environ.get("SCRATCH_DIR", "/scratch")), **given)


class InvalidJob(ValueError):
    """The request is not a job this service can render."""


@dataclass(frozen=True)
class Manifest:
    fps: int
    sizes: list[int]
    max_output_bytes: int
    sha256: str

    @classmethod
    def parse(cls, raw: bytes, settings: Settings) -> Manifest:
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise InvalidJob("The manifest is not JSON.") from None
        if not isinstance(data, dict) or data.keys() != {"version", "fps", "sizes", "max_output_bytes"}:
            raise InvalidJob("The manifest has missing or unknown fields.")
        if data["version"] != MANIFEST_VERSION:
            raise InvalidJob("The manifest version is not supported.")
        if type(data["fps"]) is not int or data["fps"] not in video.FPS_CHOICES:
            raise InvalidJob("The frame rate is not supported.")
        sizes = data["sizes"]
        if not isinstance(sizes, list) or not 0 < len(sizes) <= MAX_PHOTOS:
            raise InvalidJob("The number of photos is out of range.")
        if any(type(size) is not int or not 0 < size <= MAX_PHOTO_BYTES for size in sizes):
            raise InvalidJob("A photo size is out of range.")
        if sum(sizes) > settings.max_job_bytes:
            raise InvalidJob("The photos are too large for one job.")
        limit = data["max_output_bytes"]
        if type(limit) is not int or limit <= 0:
            raise InvalidJob("The output limit is out of range.")
        return cls(data["fps"], sizes, min(limit, settings.max_output_bytes),
                   hashlib.sha256(raw).hexdigest())


@dataclass(eq=False)
class Job:
    job: str
    attempt: int
    folder: Path
    state: str = "receiving"
    manifest: Manifest | None = None
    seen: float = field(default_factory=monotonic)
    task: asyncio.Task | None = None
    error: str = ""
    size: int = 0
    sha256: str = ""
    frames: int = 0

    @property
    def video(self) -> Path:
        return self.folder / "video.mp4"

    def describe(self) -> dict:
        return {
            "job": self.job,
            "attempt": self.attempt,
            "state": self.state,
            "manifest_sha256": self.manifest.sha256 if self.manifest else "",
            "frames": self.frames,
            "size": self.size,
            "sha256": self.sha256,
            "error": self.error,
        }


def _file_sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class Renderer:
    """Holds at most one job."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.current: Job | None = None

    def clear_scratch(self) -> None:
        self.settings.scratch.mkdir(parents=True, exist_ok=True)
        for path in self.settings.scratch.glob("job-*"):
            shutil.rmtree(path)

    def find(self, job: str, attempt: int) -> Job | None:
        current = self.current
        if current is None or (current.job, current.attempt) != (job, attempt):
            return None
        current.seen = monotonic()
        return current

    async def receive(self, job: str, attempt: int, content: StreamReader) -> Job:
        """Store a whole job, then start rendering it."""
        folder = Path(tempfile.mkdtemp(prefix="job-", dir=self.settings.scratch))
        current = self.current = Job(job, attempt, folder)
        try:
            async with asyncio.timeout(self.settings.upload_seconds):
                await self._store(current, content)
        except BaseException:
            await self.drop(current)
            raise
        current.state = "running"
        current.seen = monotonic()
        current.task = asyncio.create_task(self._render(current))
        return current

    async def _store(self, job: Job, content: StreamReader) -> None:
        async def read(count: int) -> bytes:
            async with asyncio.timeout(self.settings.upload_idle_seconds):
                data = await content.readexactly(count)
            if self.current is not job:
                raise InvalidJob("The job was deleted during its upload.")
            job.seen = monotonic()
            return data

        length = int.from_bytes(await read(4))
        if not 0 < length <= MAX_MANIFEST_BYTES:
            raise InvalidJob("The manifest size is out of range.")
        job.manifest = Manifest.parse(await read(length), self.settings)
        needed = sum(job.manifest.sizes) + job.manifest.max_output_bytes
        if shutil.disk_usage(job.folder).free < needed:
            raise web.HTTPInsufficientStorage(reason="Not enough scratch space for this job.")
        photos = job.folder / "photos"
        photos.mkdir()
        for index, size in enumerate(job.manifest.sizes):
            photo = await read(size)
            await asyncio.to_thread((photos / f"{index:08d}.jpg").write_bytes, photo)
        async with asyncio.timeout(self.settings.upload_idle_seconds):
            if await content.read(1):
                raise InvalidJob("The upload is longer than its manifest says.")

    async def _render(self, job: Job) -> None:
        manifest = job.manifest
        photos = len(manifest.sizes)
        limit = max(self.settings.minimum_render_seconds,
                    photos * self.settings.render_seconds_per_photo)
        started = monotonic()
        try:
            async with asyncio.timeout(limit):
                await video.encode(job.folder / "photos", job.video, manifest.fps,
                                   manifest.max_output_bytes, self.settings.threads)
                encoded = monotonic()
                frames = await video.decoded_frames(job.video, self.settings.threads)
            if frames != photos:
                raise video.RenderError(f"the video decodes to {frames} frames instead of {photos}")
            job.sha256 = await asyncio.to_thread(_file_sha256, job.video)
            job.size, job.frames = job.video.stat().st_size, frames
        except TimeoutError:
            self._fail(job, f"rendering took longer than {limit:.0f} seconds")
        except (video.RenderError, OSError) as err:
            self._fail(job, str(err))
        except Exception:
            _LOGGER.exception("Unexpected error in job %s attempt %d", job.job, job.attempt)
            self._fail(job, "unexpected error, see the renderer log")
        else:
            job.state = "complete"
            _LOGGER.info("Job %s attempt %d: %d frames, encoded in %.1f s, verified in %.1f s",
                         job.job, job.attempt, frames, encoded - started, monotonic() - encoded)
        # The photos are only needed to encode. A failed video is of no use to anyone.
        await asyncio.to_thread(shutil.rmtree, job.folder / "photos", ignore_errors=True)
        if job.state == "failed":
            job.video.unlink(missing_ok=True)

    @staticmethod
    def _fail(job: Job, error: str) -> None:
        job.state, job.error = "failed", error
        _LOGGER.warning("Job %s attempt %d failed: %s", job.job, job.attempt, error)

    async def drop(self, job: Job) -> None:
        """Stop the job if it still runs and remove everything it stored."""
        if self.current is job:
            self.current = None
        if job.task is not None:
            job.task.cancel()
            await asyncio.wait([job.task])
        await asyncio.to_thread(shutil.rmtree, job.folder, ignore_errors=True)

    async def expire(self) -> None:
        while True:
            await asyncio.sleep(min(60, self.settings.silent_seconds))
            job = self.current
            if job is not None and monotonic() - job.seen > self.settings.silent_seconds:
                _LOGGER.warning("Job %s attempt %d dropped: the app stopped asking about it",
                                job.job, job.attempt)
                await self.drop(job)


_RENDERER = web.AppKey("renderer", Renderer)


def _identity(request: web.Request) -> tuple[str, int]:
    return request.match_info["job"], int(request.match_info["attempt"])


def _find(request: web.Request) -> Job:
    job = request.app[_RENDERER].find(*_identity(request))
    if job is None:
        raise web.HTTPNotFound(reason="There is no such job.")
    return job


async def _put(request: web.Request) -> web.Response:
    renderer = request.app[_RENDERER]
    identity = _identity(request)
    if (job := renderer.find(*identity)) is not None and job.state != "receiving":
        return web.json_response(job.describe())
    if (current := renderer.current) is not None:
        return web.json_response(
            {"error": "Another job is active.", "active": current.describe()}, status=409
        )
    try:
        job = await renderer.receive(*identity, request.content)
    except InvalidJob as err:
        return web.json_response({"error": str(err)}, status=422)
    except (asyncio.IncompleteReadError, ClientError, ConnectionError):
        return web.json_response({"error": "The upload stopped early."}, status=400)
    except TimeoutError:
        return web.json_response({"error": "The upload took too long."}, status=408)
    _LOGGER.info("Job %s attempt %d received: %d photos, %d bytes",
                 job.job, job.attempt, len(job.manifest.sizes), sum(job.manifest.sizes))
    return web.json_response(job.describe(), status=202)


async def _get(request: web.Request) -> web.Response:
    return web.json_response(_find(request).describe())


async def _result(request: web.Request) -> web.StreamResponse:
    job = _find(request)
    if job.state != "complete":
        raise web.HTTPConflict(reason=f"The job is {job.state}.")
    return web.FileResponse(job.video, headers={"Content-Type": "video/mp4"})


async def _delete(request: web.Request) -> web.Response:
    renderer = request.app[_RENDERER]
    if (job := renderer.find(*_identity(request))) is not None:
        await renderer.drop(job)
    return web.Response(status=204)


@web.middleware
async def _json_errors(request: web.Request, handler) -> web.StreamResponse:
    try:
        return await handler(request)
    except web.HTTPException as err:
        return web.json_response({"error": err.reason}, status=err.status)
    except Exception:
        _LOGGER.exception("Unexpected renderer error")
        return web.json_response({"error": "Unexpected renderer error."}, status=500)


async def _run_renderer(app: web.Application) -> AsyncIterator[None]:
    renderer = app[_RENDERER]
    await asyncio.to_thread(renderer.clear_scratch)
    expiry = asyncio.create_task(renderer.expire())
    yield
    expiry.cancel()
    if renderer.current is not None:
        await renderer.drop(renderer.current)


def create_app(settings: Settings) -> web.Application:
    app = web.Application(middlewares=[_json_errors])
    app[_RENDERER] = Renderer(settings)
    app.cleanup_ctx.append(_run_renderer)
    path = r"/v1/jobs/{job:[0-9a-f]{32}}/{attempt:[1-9][0-9]{0,8}}"
    app.add_routes([
        web.put(path, _put),
        web.get(path, _get),
        web.get(path + "/result", _result),
        web.delete(path, _delete),
    ])
    return app


def create_health_app() -> web.Application:
    """The kubelet has no client certificate, so its check gets its own port and nothing else."""
    async def health(request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_get("/health", health)
    return app


def tls_context(certificate: Path, key: Path, clients: Path) -> ssl.SSLContext:
    """Accept only the certificates listed in clients. There is no certificate authority.

    An empty list accepts nobody, so the renderer can be deployed before its first client.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(certificate, key)
    if clients.read_text().strip():
        context.load_verify_locations(clients)
    else:
        _LOGGER.warning("%s is empty, so nobody can use this renderer yet", clients)
    return context


async def main() -> None:
    tls = Path(os.environ.get("TLS_DIR", "/tls"))
    context = tls_context(tls / "tls.crt", tls / "tls.key", tls / "client.crt")
    runners = []
    try:
        for app, port, ssl_context in (
            (create_app(Settings.from_environment()), 8443, context),
            (create_health_app(), 8080, None),
        ):
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
            runners.append(runner)
            await runner.setup()
            await web.TCPSite(runner, port=port, ssl_context=ssl_context).start()
        _LOGGER.info("WittCam renderer started")
        stop = asyncio.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(name, stop.set)
        await stop.wait()
    finally:
        for runner in runners:
            await runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())

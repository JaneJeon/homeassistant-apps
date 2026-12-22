"""Work through the render queue, one video at a time."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
import hashlib
import logging
from pathlib import Path
from time import time
from zoneinfo import ZoneInfo

from archive import Archive, ArchiveError
from jobs import EXPORT, RUNNING, Job, JobGone, JobQueue
from render_client import (
    PhotoUnavailable,
    RenderClient,
    RendererUnavailable,
    RenderFailed,
    build_manifest,
)

_LOGGER = logging.getLogger(__name__)

POLL_SECONDS = 2
FIRST_RETRY_SECONDS = 15
LONGEST_RETRY_SECONDS = 5 * 60
SCHEDULED_RETRY_SECONDS = 60 * 60
EXPORT_TRIES = 3
# An outage this long is worth telling someone about. Shorter ones fix themselves.
QUIET_OUTAGE_SECONDS = 24 * 60 * 60

NOT_CONFIGURED = "No renderer is set up in the WittCam app options."


class _RenderLost(Exception):
    """The renderer forgot a job that it had accepted."""


class Dispatcher:
    """Sends queued videos to the renderer and publishes what comes back.

    The queue on disk is the only record. Whatever happens to the app, the network or the
    renderer, the next try starts by asking the renderer what became of the last one.
    """

    def __init__(
        self,
        archive: Archive,
        queue: JobQueue,
        client: RenderClient | None,
        zone: ZoneInfo,
        *,
        export_changed: Callable[[Job, str, str], Awaitable[None]],
        trouble_changed: Callable[[str | None], Awaitable[None]],
        schedule_growth: Callable[[], None],
    ) -> None:
        self.archive = archive
        self.queue = queue
        self.client = client
        self.zone = zone
        self.export_changed = export_changed
        self.trouble_changed = trouble_changed
        self.schedule_growth = schedule_growth
        self.waiting = "" if client else NOT_CONFIGURED
        self._retry_seconds = FIRST_RETRY_SECONDS
        self._sent = False  # Whether the renderer may be working on the current job.
        self._wake = asyncio.Event()

    def wake(self) -> None:
        """Look at the queue now, without waiting for the next retry."""
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                delay = await self._step()
            except Exception:
                _LOGGER.exception("The WittCam render queue is not working")
                delay = LONGEST_RETRY_SECONDS
            if delay != 0:
                try:
                    async with asyncio.timeout(delay):
                        await self._wake.wait()
                except TimeoutError:
                    pass

    async def _step(self) -> float | None:
        """Do at most one job. Returns the seconds until the next look, or None for no limit."""
        if self.client is None:
            await self._report_waiting()
            return LONGEST_RETRY_SECONDS
        job = await asyncio.to_thread(self.queue.claim, time())
        if job is None:
            due = await asyncio.to_thread(self.queue.next_due)
            return None if due is None else max(0.01, due - time())
        self._sent = job.state == RUNNING
        try:
            await self._render(job)
        except JobGone:
            _LOGGER.info("%s: cancelled", _name(job))
        except RendererUnavailable as err:
            return await self._wait_for_renderer(job, err)
        except _RenderLost as err:
            # Another video may go first, in case this one is what stops the renderer.
            _LOGGER.warning("%s: %s", _name(job), err)
            await self._requeue(job, _backoff(job.attempt))
        except (RenderFailed, PhotoUnavailable, ArchiveError, OSError) as err:
            await self._failed(job, err)
        except Exception as err:
            _LOGGER.exception("%s: unexpected error", _name(job))
            await self._failed(job, err)
        await self._report_trouble()
        return 0

    async def _render(self, job: Job) -> None:
        # Always ask first. After a restart or an outage the video may be ready already.
        attempt = max(job.attempt, 1)
        state = await self.client.status(job.id, attempt)
        self._sent = state is not None
        await self._renderer_answered(job)
        if job.kind == EXPORT:
            await self.export_changed(job, "running", "")
        if state is not None and state.get("state") == "receiving":
            await self.client.delete(job.id, attempt)
            state = None
        if state is None:
            job = await self._send(job)
            self._sent = True
        while state is None or state.get("state") == "running":
            if state is not None:
                await asyncio.sleep(POLL_SECONDS)
            state = await self.client.status(job.id, job.attempt)
            if state is None:
                raise _RenderLost("the renderer restarted before the video was ready")
        try:
            if state.get("state") != "complete":
                raise RenderFailed(str(state.get("error") or "The renderer gave no reason."))
            await self._publish(job, state)
        except (RenderFailed, ArchiveError, OSError):
            await self._forget(job)
            raise
        await self._forget(job)

    async def _send(self, job: Job) -> Job:
        photos = [self.archive.work_dir / photo for photo in job.photos]
        limit = await asyncio.to_thread(self.archive.output_limit)
        manifest = await asyncio.to_thread(build_manifest, job.fps, photos, limit)
        job = await asyncio.to_thread(
            self.queue.start_attempt, job, hashlib.sha256(manifest).hexdigest()
        )
        _LOGGER.info("%s: sending %d photos, attempt %d", _name(job), len(photos), job.attempt)
        await self.client.send(job.id, job.attempt, manifest, photos)
        return job

    async def _publish(self, job: Job, state: dict) -> None:
        size, sha256 = state.get("size"), state.get("sha256")
        if state.get("manifest_sha256") != job.manifest_sha256:
            raise RenderFailed("The renderer made this video from other photos.")
        if state.get("frames") != len(job.photos):
            raise RenderFailed(
                f"The video has {state.get('frames')} frames for {len(job.photos)} photos."
            )
        if type(size) is not int or not 0 < size or not isinstance(sha256, str):
            raise RenderFailed("The renderer described the video incorrectly.")

        temporary: Path = await asyncio.to_thread(
            self.archive.new_video_file, job.kind, job.target, size
        )
        try:
            await self.client.fetch(job.id, job.attempt, temporary, size, sha256)
            if not await asyncio.to_thread(self.queue.holds, job.id):
                _LOGGER.info("%s: cancelled, the video is thrown away", _name(job))
                return
            await asyncio.to_thread(
                self.archive.publish, job.kind, job.target, job.photos, temporary, sha256
            )
        finally:
            temporary.unlink(missing_ok=True)
        _LOGGER.info("%s: published %d frames, %d bytes", _name(job), len(job.photos), size)
        # The job leaves the queue last. If the app stops before that, it repeats these steps.
        if job.kind == EXPORT:
            await self.export_changed(job, "complete", "")
        else:
            await asyncio.to_thread(self.schedule_growth)
        await asyncio.to_thread(self.queue.finish, job.id)

    async def _forget(self, job: Job) -> None:
        """Let the renderer delete its copy. If this fails, it does so by itself later."""
        try:
            await self.client.delete(job.id, job.attempt)
        except RendererUnavailable as err:
            _LOGGER.info("%s: the renderer kept its copy: %s", _name(job), err)

    async def _renderer_answered(self, job: Job) -> None:
        self._retry_seconds = FIRST_RETRY_SECONDS
        if not self.waiting:
            return
        _LOGGER.info("The renderer is back")
        self.waiting = ""
        export = await asyncio.to_thread(self.queue.export)
        if export is not None and export.id != job.id:
            await self.export_changed(export, "queued", "")

    async def _wait_for_renderer(self, job: Job, err: RendererUnavailable) -> float:
        if self.waiting != str(err):
            _LOGGER.warning("Videos are waiting for the renderer: %s", err)
        self.waiting = str(err)
        if not self._sent:
            # Nothing ties the queue to this job. A new custom export may go first.
            await self._requeue(job)
        await self._report_waiting()
        delay = self._retry_seconds
        self._retry_seconds = min(delay * 2, LONGEST_RETRY_SECONDS)
        return delay

    async def _report_waiting(self) -> None:
        export = await asyncio.to_thread(self.queue.export)
        if export is not None:
            await self.export_changed(export, "waiting", self.waiting)
        await self._report_trouble()

    async def _requeue(self, job: Job, delay: float = 0, *, failures=None, error=None) -> None:
        await asyncio.to_thread(
            self.queue.requeue,
            job,
            not_before=time() + delay if delay else 0,
            failures=job.failures if failures is None else failures,
            error=job.error if error is None else error,
        )
        if delay and job.kind == EXPORT:
            await self.export_changed(job, "queued", "")

    async def _failed(self, job: Job, err: Exception) -> None:
        failures = job.failures + 1
        _LOGGER.warning("%s failed (%d): %s", _name(job), failures, err)
        if isinstance(err, PhotoUnavailable) and job.kind != EXPORT:
            # The next maintenance run selects this video's photos again.
            await asyncio.to_thread(self.queue.finish, job.id)
        elif job.kind == EXPORT and (
            failures >= EXPORT_TRIES or isinstance(err, (PhotoUnavailable, ArchiveError))
        ):
            await self.export_changed(job, "failed", str(err))
            await asyncio.to_thread(self.queue.finish, job.id)
        else:
            delay = _backoff(failures) if job.kind == EXPORT else SCHEDULED_RETRY_SECONDS
            await self._requeue(job, delay, failures=failures, error=str(err))

    async def _report_trouble(self) -> None:
        jobs = await asyncio.to_thread(self.queue.scheduled)
        trouble = [f"{_name(job)}: {job.error}" for job in jobs if job.error]
        if self.waiting and jobs and time() - jobs[0].created > QUIET_OUTAGE_SECONDS:
            since = datetime.fromtimestamp(jobs[0].created, UTC).astimezone(self.zone)
            trouble.append(
                f"Videos have waited for the renderer since {since:%Y-%m-%d %H:%M}: {self.waiting}"
            )
        await self.trouble_changed("; ".join(trouble) or None)


def _backoff(tries: int) -> float:
    return min(FIRST_RETRY_SECONDS * 2 ** max(tries - 1, 0), LONGEST_RETRY_SECONDS)


def _name(job: Job) -> str:
    names = {"daily": f"Daily video {job.target}", "growth": "Plant growth video"}
    return names.get(job.kind, "Custom export")

"""Schedule daylight captures and queue videos independently of Home Assistant."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import sunrise, sunset

from archive import (
    ALL_PHOTOS_FPS,
    FRAME_INTERVAL_SECONDS,
    ONE_PHOTO_A_DAY_FPS,
    Archive,
    ArchiveError,
)
from client import InvalidJpeg, WittcamClient
from dispatcher import NOT_CONFIGURED, Dispatcher
from jobs import EXPORT, Job, JobQueue
from render_client import RenderClient

_LOGGER = logging.getLogger(__name__)
_MAINTENANCE_RETRY = timedelta(hours=1)
_WAITING = "Waiting for the renderer. The export starts by itself when it is back."
_UNFINISHED = {"waiting", "queued", "running"}
# Older integrations know only idle, queued, running, complete and failed.
_EXPORT_STATES = {
    "idle": "idle",
    "waiting": "queued",
    "queued": "queued",
    "running": "running",
    "complete": "complete",
    "failed": "failed",
    "cancelled": "idle",
}


def daylight(
    observer: Observer, day: date, zone: ZoneInfo
) -> tuple[datetime, datetime]:
    try:
        return sunrise(observer, day, zone), sunset(observer, day, zone)
    except ValueError as err:
        raise ArchiveError(
            f"Could not determine sunrise and sunset for {day}: {err}"
        ) from err


class Status:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self.data = {
            "last_capture": None,
            "capture_error": None,
            "archive_error": None,
            "export": {"id": "", "state": "idle", "message": "", "count": 0},
            "export_phase": "idle",
            # The export that Custom/Latest.mp4 holds. It stays while the next one renders.
            "latest_export": None,
        }
        try:
            with path.open() as source:
                previous = json.load(source)
            for key in ("last_capture", "capture_error", "archive_error"):
                if isinstance(previous.get(key), str):
                    self.data[key] = previous[key]
            job = previous["export"]
            export = {key: job[key] for key in ("id", "state", "message", "count")}
            if export["state"] not in _EXPORT_STATES.values():
                raise ValueError("unknown export state")
            phase = previous.get("export_phase")
            if _EXPORT_STATES.get(phase) != export["state"]:
                phase = export["state"]  # Written by version 1.2.0.
            if phase in _UNFINISHED:
                # The render queue decides whether this export goes on.
                phase = export["state"] = "queued"
            self.data.update(export=export, export_phase=phase)
            latest = previous.get("latest_export")
            if latest is None and phase == "complete":
                latest = {key: export[key] for key in ("id", "message", "count")}
            if isinstance(latest, dict):
                self.data["latest_export"] = latest
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            _LOGGER.warning("Could not restore the WittCam status file", exc_info=True)

    def _write(self, payload: str) -> None:
        fd, name = tempfile.mkstemp(prefix=".status-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as target:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)

    async def save(self) -> None:
        async with self.lock:
            snapshot = json.dumps(self.data) + "\n"
            try:
                await asyncio.to_thread(self._write, snapshot)
            except OSError:
                _LOGGER.exception("Could not save WittCam status")

    async def update(self, **changes) -> None:
        if all(self.data[key] == value for key, value in changes.items()):
            return
        self.data.update(changes)
        await self.save()


class ArchiveUnavailable(ArchiveError):
    """The archive has yet to initialize."""


class ExportBusy(Exception):
    """An export is already queued or running."""


class ExportNotCancelled(Exception):
    """The export is rendering, finished or unknown."""


class Recorder:
    def __init__(
        self,
        client: WittcamClient,
        status: Status,
        work_dir: Path,
        media_dir: Path,
        observer: Observer,
        zone: ZoneInfo,
        render_client: RenderClient | None = None,
    ) -> None:
        self.client = client
        self.render_client = render_client
        self.status = status
        self.work_dir = work_dir
        self.media_dir = media_dir
        self.observer = observer
        self.zone = zone
        self.archive = None
        self.queue = None
        self.dispatcher = None
        self.dispatcher_task = None
        self.maintenance_error = None
        self.render_error = None
        self.initialization = None
        self.capture_task = None
        self.capture_day = None
        self.maintenance_task = None
        self.maintenance_day = None
        self.retry_at = None
        self.migration_failure = None
        self.export_task = None
        self.schedule_task = None
        self.stopping = False

    def solar_events(self, day: date) -> tuple[datetime, datetime]:
        return daylight(self.observer, day, self.zone)

    def _latest_slot(self, archive: Archive) -> datetime | None:
        for _, folder in reversed(list(archive._dated_directories(archive.originals))):
            latest = max(
                (slot for slot, _ in archive._frame_paths(folder)), default=None
            )
            if latest is not None:
                return datetime.fromtimestamp(latest, self.zone)
        return None

    async def _initialize(self, now: datetime) -> None:
        try:
            archive = await asyncio.to_thread(
                Archive, self.work_dir, self.media_dir, daylight=self.solar_events
            )
            queue = await asyncio.to_thread(
                JobQueue, self.work_dir / "queue.sqlite3"
            )
        except Exception as err:
            _LOGGER.exception("Could not initialize the WittCam archive")
            await self._archive_trouble(f"Archive initialization: {err}")
            return
        await self._restore_export(await asyncio.to_thread(queue.export))

        try:
            await asyncio.to_thread(archive.migrate_legacy, now)
        except Exception as err:
            _LOGGER.exception("Could not migrate legacy WittCam photos")
            self.migration_failure = now.date(), f"Archive: {err}"
            await self._archive_trouble(self.migration_failure[1])

        try:
            last_slot = await asyncio.to_thread(self._latest_slot, archive)
        except (OSError, ValueError, OverflowError):
            _LOGGER.exception("Could not determine the latest WittCam capture")
        else:
            if last_slot is not None:
                await self.status.update(last_capture=last_slot.isoformat())
        self.queue = queue
        self.dispatcher = Dispatcher(
            archive,
            queue,
            self.render_client,
            self.zone,
            export_changed=self._export_changed,
            trouble_changed=self._render_trouble,
            schedule_growth=lambda: archive.schedule_growth(
                datetime.now(self.zone).date(), queue
            ),
        )
        self.archive = archive
        await self.status.save()
        if not self.stopping:
            self.dispatcher_task = asyncio.create_task(self.dispatcher.run())

    async def _archive_trouble(self, message: str | None) -> None:
        self.maintenance_error = message
        await self._update_archive_error()

    async def _render_trouble(self, message: str | None) -> None:
        self.render_error = message
        await self._update_archive_error()

    async def _update_archive_error(self) -> None:
        errors = filter(None, (self.maintenance_error, self.render_error))
        await self.status.update(archive_error="; ".join(errors) or None)

    async def _get_archive(self) -> Archive:
        if self.initialization is not None:
            await asyncio.shield(self.initialization)
        if self.archive is None:
            raise ArchiveUnavailable(
                "The archive is unavailable. Try again after it initializes."
            )
        return self.archive

    async def _capture(self, now: datetime, startup: bool) -> None:
        try:
            archive = await self._get_archive()
        except ArchiveUnavailable:
            return
        if self.stopping:
            return

        slot = int(now.timestamp()) // FRAME_INTERVAL_SECONDS * FRAME_INTERVAL_SECONDS
        try:
            rising, setting = self.solar_events(now.date())
            if not rising.timestamp() <= now.timestamp() < setting.timestamp():
                return
            if startup and slot < rising.timestamp():
                return

            try:
                jpeg = await self.client.async_snapshot()
            except InvalidJpeg:
                _LOGGER.warning(
                    "Retrying an invalid JPEG for the %s capture", now.isoformat()
                )
                jpeg = await self.client.async_snapshot()
            await asyncio.to_thread(archive.store_frame, now, jpeg)
        except Exception as err:
            _LOGGER.warning("WittCam capture failed: %s", err)
            await self.status.update(capture_error=f"Capture: {err}")
        else:
            timestamp = datetime.fromtimestamp(slot, self.zone).isoformat()
            _LOGGER.info("WittCam capture saved for %s", timestamp)
            await self.status.update(last_capture=timestamp, capture_error=None)

    async def _maintain(
        self, now: datetime, previous_capture: asyncio.Task | None
    ) -> None:
        try:
            archive = await self._get_archive()
        except ArchiveUnavailable:
            self.retry_at = datetime.now(UTC) + _MAINTENANCE_RETRY
            return
        if previous_capture is not None:
            await asyncio.shield(previous_capture)
        if self.stopping:
            return

        trouble = None
        try:
            await asyncio.to_thread(archive.maintain, now, self.queue)
        except Exception as err:
            if self.stopping:
                return
            _LOGGER.warning("WittCam archive maintenance failed: %s", err)
            trouble = f"Archive: {err}"
        self.dispatcher.wake()

        self.retry_at = datetime.now(UTC) + _MAINTENANCE_RETRY if trouble else None
        if self.migration_failure is not None:
            if self.migration_failure[0] < now.date():
                self.migration_failure = None
            elif trouble is None:
                trouble = self.migration_failure[1]
        await self._archive_trouble(trouble)

    def _schedule(self, now: datetime, *, startup: bool = False) -> None:
        day = now.date()
        capture_running = self.capture_task is not None and not self.capture_task.done()
        if (self.maintenance_task is None or self.maintenance_task.done()) and (
            self.maintenance_day != day
            or (self.retry_at is not None and now >= self.retry_at)
        ):
            self.maintenance_day = day
            if self.archive is None:
                self.initialization = asyncio.create_task(self._initialize(now))
            previous_capture = (
                self.capture_task
                if capture_running and self.capture_day < day
                else None
            )
            self.maintenance_task = asyncio.create_task(
                self._maintain(now, previous_capture)
            )
        if not capture_running:
            self.capture_day = day
            self.capture_task = asyncio.create_task(self._capture(now, startup))

    async def _clock(self, started: datetime) -> None:
        next_slot = (
            int(started.timestamp()) // FRAME_INTERVAL_SECONDS + 1
        ) * FRAME_INTERVAL_SECONDS
        while True:
            now = datetime.now(UTC).timestamp()
            if now < next_slot:
                await asyncio.sleep(next_slot - now)
                continue
            slot = int(now) // FRAME_INTERVAL_SECONDS * FRAME_INTERVAL_SECONDS
            self._schedule(datetime.fromtimestamp(slot, self.zone))
            next_slot = slot + FRAME_INTERVAL_SECONDS

    def start(self) -> None:
        started = datetime.now(self.zone)
        self._schedule(started, startup=True)
        self.schedule_task = asyncio.create_task(self._clock(started))

    async def queue_export(self, start: datetime, end: datetime, daily: bool) -> str:
        """Queue an export. It survives a restart once this returns."""
        if self.status.data["export_phase"] in _UNFINISHED or self.stopping:
            raise ExportBusy
        job_id = uuid4().hex
        interval = (
            f"{start:%Y-%m-%d %H:%M:%S} through {end:%Y-%m-%d %H:%M:%S} ({self.zone})."
        )
        self._set_export(job_id, "queued", f"Export queued.\n\n{interval}")
        self.export_task = asyncio.create_task(
            self._select_export(job_id, start, end, daily, interval)
        )
        # A caller that hangs up must not leave the export half queued.
        await asyncio.shield(self.export_task)
        return job_id

    async def _select_export(
        self, job_id: str, start: datetime, end: datetime, daily: bool, interval: str
    ) -> None:
        details = {"interval": interval}
        if daily:
            details["dates"] = (end.date() - start.date()).days + 1
        try:
            archive = await self._get_archive()
            photos = await asyncio.to_thread(
                archive.select_range, start, end, daily=daily
            )
            fps = ONE_PHOTO_A_DAY_FPS if daily else ALL_PHOTOS_FPS
            await asyncio.to_thread(
                self.queue.add, EXPORT, job_id, fps, photos, details, job_id=job_id
            )
        except Exception as err:
            if isinstance(err, (ArchiveError, OSError)):
                reason = f"Export failed. {err}"
            else:
                _LOGGER.exception("Unexpected error queueing a WittCam time-lapse")
                reason = "Export failed. See the WittCam app log for details."
            self._set_export(job_id, "failed", f"{reason}\n\n{interval}")
        else:
            if self.dispatcher.waiting and self.status.data["export_phase"] == "queued":
                message = self._waiting_message()
                self._set_export(job_id, "waiting", f"{message}\n\n{interval}")
            self.dispatcher.wake()
        await self.status.save()

    async def cancel_export(self, job_id: str) -> None:
        """Remove an export that has not started to render."""
        data = self.status.data
        removed = (
            data["export"]["id"] == job_id
            and data["export_phase"] in _UNFINISHED
            and self.queue is not None
            and await asyncio.to_thread(
                self.queue.cancel_export,
                job_id,
                # During an outage the last known state can be out of date for days.
                even_if_running=bool(self.dispatcher.waiting),
            )
        )
        if not removed:
            raise ExportNotCancelled
        self._set_export(job_id, "cancelled", "Export cancelled.")
        await self.status.save()

    def _waiting_message(self) -> str:
        return _WAITING if self.render_client else f"Export queued. {NOT_CONFIGURED}"

    def _set_export(self, job_id: str, phase: str, message: str, count: int = 0) -> None:
        self.status.data["export_phase"] = phase
        self.status.data["export"] = {
            "id": job_id,
            "state": _EXPORT_STATES[phase],
            "message": message,
            "count": count,
        }

    async def _restore_export(self, job: Job | None) -> None:
        """Make the reported export match the render queue after a start."""
        if job is not None:
            message = f"Export queued.\n\n{job.details['interval']}"
            self._set_export(job.id, "queued", message)
        elif self.status.data["export_phase"] in _UNFINISHED:
            self._set_export(
                self.status.data["export"]["id"],
                "failed",
                "Export stopped because the WittCam app restarted.",
            )

    async def _export_changed(self, job: Job, phase: str, reason: str) -> None:
        data = self.status.data
        if data["export"]["id"] != job.id or data["export_phase"] not in _UNFINISHED:
            return  # Cancelled in the meantime.
        count = 0
        if phase == "waiting":
            message = self._waiting_message()
        elif phase == "running":
            message = "Rendering the export."
        elif phase == "failed":
            message = f"Export failed. {reason}"
        elif phase == "complete":
            count = len(job.photos)
            photos = "photo" if count == 1 else "photos"
            message = f"Exported {count} {photos} to Custom → Latest.mp4."
            skipped = job.details.get("dates", count) - count
            if skipped > 0:
                dates = "date" if skipped == 1 else "dates"
                message += f"\n\nSkipped {skipped} {dates} with no daylight photos."
        else:
            message = "Export queued."
        before = data["export"]
        self._set_export(
            job.id, phase, f"{message}\n\n{job.details['interval']}", count
        )
        if phase == "complete":
            data["latest_export"] = {
                key: data["export"][key] for key in ("id", "message", "count")
            }
        if data["export"] != before:
            await self.status.save()

    def stop(self) -> None:
        self.stopping = True
        for task in (self.schedule_task, self.dispatcher_task):
            if task is not None:
                task.cancel()
        if self.archive is not None:
            self.archive.stop_recovery()

    async def wait_stopped(self) -> None:
        tasks = (
            self.schedule_task,
            self.initialization,
            self.capture_task,
            self.maintenance_task,
            self.export_task,
            self.dispatcher_task,
        )
        results = await asyncio.gather(
            *(task for task in tasks if task is not None), return_exceptions=True
        )
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.error("WittCam task failed", exc_info=result)
        if self.render_client is not None:
            await self.render_client.close()
        if self.queue is not None:
            await asyncio.to_thread(self.queue.close)
        await self.client.finish_snapshot()

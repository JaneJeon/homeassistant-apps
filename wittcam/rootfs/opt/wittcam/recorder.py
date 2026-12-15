"""Schedule daylight captures and publish videos independently of Home Assistant."""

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

from archive import FRAME_INTERVAL_SECONDS, Archive, ArchiveError
from client import InvalidJpeg, WittcamClient

_LOGGER = logging.getLogger(__name__)
_MAINTENANCE_RETRY = timedelta(hours=1)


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
        }
        try:
            with path.open() as source:
                previous = json.load(source)
            for key in ("last_capture", "capture_error", "archive_error"):
                if isinstance(previous.get(key), str):
                    self.data[key] = previous[key]
            job = previous["export"]
            export = {key: job[key] for key in ("id", "state", "message", "count")}
            if export["state"] in {"idle", "queued", "running", "complete", "failed"}:
                self.data["export"] = export
            if export["state"] in {"queued", "running"}:
                self.data["export"] = {
                    **export,
                    "state": "failed",
                    "message": "Export stopped because the WittCam app restarted.",
                }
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


class Recorder:
    def __init__(
        self,
        client: WittcamClient,
        status: Status,
        work_dir: Path,
        media_dir: Path,
        observer: Observer,
        zone: ZoneInfo,
    ) -> None:
        self.client = client
        self.status = status
        self.work_dir = work_dir
        self.media_dir = media_dir
        self.observer = observer
        self.zone = zone
        self.archive = None
        self.encoder_lock = asyncio.Lock()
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
        except Exception as err:
            _LOGGER.exception("Could not initialize the WittCam archive")
            await self.status.update(archive_error=f"Archive initialization: {err}")
            return

        try:
            await asyncio.to_thread(archive.migrate_legacy, now)
        except Exception as err:
            _LOGGER.exception("Could not migrate legacy WittCam photos")
            self.migration_failure = now.date(), f"Archive: {err}"
            await self.status.update(archive_error=self.migration_failure[1])

        try:
            last_slot = await asyncio.to_thread(self._latest_slot, archive)
        except (OSError, ValueError, OverflowError):
            _LOGGER.exception("Could not determine the latest WittCam capture")
        else:
            if last_slot is not None:
                await self.status.update(last_capture=last_slot.isoformat())
        self.archive = archive
        # This also persists any interrupted export recovered at startup.
        await self.status.save()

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
        async with self.encoder_lock:
            if self.stopping:
                return
            try:
                await asyncio.to_thread(archive.maintain, now)
            except Exception as err:
                if self.stopping:
                    return
                _LOGGER.warning("WittCam archive maintenance failed: %s", err)
                trouble = f"Archive: {err}"

        self.retry_at = datetime.now(UTC) + _MAINTENANCE_RETRY if trouble else None
        if self.migration_failure is not None:
            if self.migration_failure[0] < now.date():
                self.migration_failure = None
            elif trouble is None:
                trouble = self.migration_failure[1]
        await self.status.update(archive_error=trouble)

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
        if self.export_task is not None and not self.export_task.done():
            raise ExportBusy
        job_id = uuid4().hex
        interval = (
            f"{start:%Y-%m-%d %H:%M:%S} through {end:%Y-%m-%d %H:%M:%S} ({self.zone})."
        )
        self.status.data["export"] = {
            "id": job_id,
            "state": "queued",
            "message": f"Export queued.\n\n{interval}",
            "count": 0,
        }
        self.export_task = asyncio.create_task(
            self._export(job_id, start, end, daily, interval)
        )
        await self.status.save()
        return job_id

    async def _export(
        self, job_id: str, start: datetime, end: datetime, daily: bool, interval: str
    ) -> None:
        async def publish(state: str, message: str, count: int = 0) -> None:
            await self.status.update(
                export={
                    "id": job_id,
                    "state": state,
                    "message": f"{message}\n\n{interval}",
                    "count": count,
                }
            )

        try:
            archive = await self._get_archive()
            async with self.encoder_lock:
                if self.stopping:
                    raise ArchiveError("WittCam app is stopping.")
                await publish("running", "Rendering the export.")
                count = await asyncio.to_thread(
                    archive.render_range, start, end, daily=daily
                )
            if count <= 0:
                raise ArchiveError("No daylight photos were found in this range.")
        except (ArchiveError, OSError) as err:
            message = (
                "Export stopped because the WittCam app is stopping."
                if self.stopping
                else f"Export failed. {err}"
            )
            await publish("failed", message)
            return
        except Exception:
            _LOGGER.exception("Unexpected error exporting a WittCam time-lapse")
            await publish(
                "failed", "Export failed. See the WittCam app log for details."
            )
            return

        photos = "photo" if count == 1 else "photos"
        message = f"Exported {count} {photos} to Custom → Latest.mp4."
        skipped = (end.date() - start.date()).days + 1 - count if daily else 0
        if skipped > 0:
            dates = "date" if skipped == 1 else "dates"
            message += f"\n\nSkipped {skipped} {dates} with no daylight photos."
        await publish("complete", message, count)

    def stop(self) -> None:
        self.stopping = True
        if self.schedule_task is not None:
            self.schedule_task.cancel()
        if self.archive is not None:
            self.archive.stop_encoding()

    async def wait_stopped(self) -> None:
        tasks = (
            self.schedule_task,
            self.initialization,
            self.capture_task,
            self.maintenance_task,
            self.export_task,
        )
        results = await asyncio.gather(
            *(task for task in tasks if task is not None), return_exceptions=True
        )
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.error("WittCam task failed", exc_info=result)
        await self.client.finish_snapshot()

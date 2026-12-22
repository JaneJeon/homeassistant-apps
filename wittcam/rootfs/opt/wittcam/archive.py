"""Durable time-lapse originals and atomic video publication."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Event, Lock
from time import monotonic

from PIL import Image

from jobs import DAILY, EXPORT, GROWTH, JobExists, JobQueue


_LOGGER = logging.getLogger(__name__)

MIN_FREE_BYTES = 5 * 1024**3
FFMPEG_TIMEOUT_SECONDS = 15 * 60
# The renderer's size limit does not count the last packet and the MP4 index.
VIDEO_OVERHEAD_BYTES = 16 * 1024**2
ALL_PHOTOS_FPS = 12
ONE_PHOTO_A_DAY_FPS = 4
DAILY_RETENTION_DAYS = 30
ORIGINAL_RETENTION_DAYS = 365
FRAME_INTERVAL_SECONDS = 5 * 60
RECOVERY_BRIGHTNESS = 70
MAX_LEGACY_FRAMES = 300  # Five-minute slots on a 25-hour day.
RECOVERY_FRAME_BUDGET = 8 * 1024**2
FRAME_NAME = re.compile(
    r"(-[0-9]{19}|[0-9]{20})_(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9][0-9]{6}\.jpg"
)


class ArchiveError(RuntimeError):
    """An archive operation could not be completed."""


class DiskSpaceLow(ArchiveError):
    """An archive write would use the free space reserve."""


class LegacyFrameConflict(ArchiveError):
    """A legacy frame and the original for the same slot have different bytes."""


class _LegacyMigrationError(ArchiveError):
    def __init__(self, failures: list[str], incomplete_days: set[date]) -> None:
        super().__init__("legacy frame migration failed: " + "; ".join(failures))
        self.incomplete_days = incomplete_days


class Archive:
    """Store current frames and publish completed local days on one shared instance."""

    def __init__(
        self,
        work_dir: Path,
        media_dir: Path,
        ffmpeg: str = "ffmpeg",
        *,
        daylight: Callable[[date], tuple[datetime, datetime]] | None = None,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.media_dir = Path(media_dir)
        self.ffmpeg = ffmpeg
        self.daylight = daylight
        self.frames = self.work_dir / "frames"
        self.originals = self.work_dir / "originals"
        self.recovered = self.work_dir / "recovered"
        self.noon = self.work_dir / "noon"
        self.verified = self.work_dir / "verified"
        self.daily = self.media_dir / "Daily"
        self.growth = self.media_dir / "Plant growth"
        self.custom = self.media_dir / "Custom"
        self._recovery_stopped = Event()
        # Maintenance decides which videos are missing while finished ones are published.
        self._publication = Lock()
        self._verified_stats: dict[date, tuple[tuple[int, ...], tuple[int, ...]]] = {}
        self._last_original_prune: date | None = None
        for directory in (self.frames, self.originals, self.recovered, self.noon, self.verified, self.daily, self.growth, self.custom):
            if directory.is_symlink():
                raise ArchiveError(f"archive directory is a symlink: {directory}")
            directory.mkdir(parents=True, exist_ok=True)
        # A stopped process can leave an unfinished recovery. Dated directories
        # are published only after all frames and the manifest have been verified.
        for directory in self.recovered.glob(".recover-*"):
            if not directory.is_symlink() and directory.is_dir():
                shutil.rmtree(directory)
        # A stopped process can leave private scratch files, never public videos.
        for directory in self.work_dir.glob("encode-*"):
            if not directory.is_symlink() and directory.is_dir():
                shutil.rmtree(directory)
        for root, pattern in ((self.frames, "*/.wittcam-*"), (self.originals, "*/.wittcam-*"),
                              (self.noon, ".wittcam-*"), (self.daily, ".wittcam-*"),
                              (self.growth, ".wittcam-*"), (self.custom, ".wittcam-*"),
                              (self.verified, ".wittcam-*"),
                              (self.work_dir, ".wittcam-*")):
            for path in root.glob(pattern):
                if not path.parent.is_symlink() and not path.is_symlink() and path.is_file():
                    path.unlink()

    @staticmethod
    def _check_time(now: datetime) -> None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("archive timestamps must be timezone-aware local datetimes")

    def _atomic_bytes(self, path: Path, data: bytes) -> None:
        parent_is_new = not path.parent.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".wittcam-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, path)
            self._sync_directory(path.parent)
            if parent_is_new:
                self._sync_directory(path.parent.parent)
        finally:
            Path(name).unlink(missing_ok=True)

    @staticmethod
    def _sync_directory(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def store_frame(self, now: datetime, jpeg: bytes) -> None:
        self._check_time(now)
        day = self.originals / now.date().isoformat()
        if day.is_symlink():
            raise ArchiveError(f"originals directory is a symlink: {day}")
        # The startup capture and the clock share a slot. A reload must not
        # speed up playback, and the two repeated fall-back hours are distinct.
        slot = int(now.timestamp()) // FRAME_INTERVAL_SECONDS * FRAME_INTERVAL_SECONDS
        local_slot = datetime.fromtimestamp(slot, now.tzinfo)
        path = day / f"{slot:020d}_{local_slot:%H%M%S%f}.jpg"
        if path.is_symlink():
            raise ArchiveError(f"original path is a symlink: {path}")
        if path.exists():
            if not path.is_file():
                raise ArchiveError(f"original path is not a file: {path}")
            return
        if shutil.disk_usage(self.originals).free - len(jpeg) < MIN_FREE_BYTES:
            raise DiskSpaceLow(f"storing a frame would leave less than {MIN_FREE_BYTES} bytes free")
        self._atomic_bytes(path, jpeg)

    @staticmethod
    def _frame_paths(folder: Path) -> Iterator[tuple[int, Path]]:
        if folder.is_symlink() or not folder.is_dir():
            return
        for path in folder.iterdir():
            match = FRAME_NAME.fullmatch(path.name)
            if match and not path.is_symlink() and path.is_file():
                slot = int(match[1])
                if slot % FRAME_INTERVAL_SECONDS == 0:
                    yield slot, path

    @staticmethod
    def _dated_directories(root: Path) -> Iterator[tuple[date, Path]]:
        for folder in sorted(root.iterdir()):
            try:
                day = date.fromisoformat(folder.name)
            except ValueError:
                continue
            if day.isoformat() == folder.name and not folder.is_symlink() and folder.is_dir():
                yield day, folder

    @staticmethod
    def _remove_empty(folder: Path) -> None:
        try:
            folder.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise

    def _migrate_legacy_through(self, latest: date) -> None:
        conflicts = []
        failures = []
        incomplete_days = set()
        for day, folder in self._dated_directories(self.frames):
            if day > latest:
                continue
            target = self.originals / folder.name
            if target.is_symlink():
                failures.append(f"originals directory is a symlink: {target}")
                incomplete_days.add(day)
                continue
            copied = []
            prior_failures = len(failures)
            try:
                pending = list(self._frame_paths(folder))
            except OSError as exc:
                failures.append(f"{folder}: {exc}")
                incomplete_days.add(day)
                continue
            for _, source in pending:
                original = target / source.name
                try:
                    target.mkdir(exist_ok=True)
                    try:
                        os.link(source, original)
                    except FileExistsError:
                        if (original.is_symlink() or not original.is_file()
                                or original.read_bytes() != source.read_bytes()):
                            conflicts.append(f"{folder.name}/{source.name}")
                            continue
                    copied.append(source)
                except OSError as exc:
                    failures.append(f"{source}: {exc}")
            try:
                if copied:
                    # Persist the original names before dropping the legacy names.
                    self._sync_directory(target)
                    self._sync_directory(self.originals)
                    for source in copied:
                        source.unlink()
                self._remove_empty(folder)
            except OSError as exc:
                failures.append(f"{folder}: {exc}")
            if len(failures) != prior_failures:
                incomplete_days.add(day)
        if conflicts:
            detail = "legacy frames conflict with originals: " + ", ".join(conflicts)
            if not failures:
                raise LegacyFrameConflict(detail)
            failures.append(detail)
        if failures:
            raise _LegacyMigrationError(failures, incomplete_days)

    def migrate_legacy(self, now: datetime) -> None:
        """Import pending frames through today before starting capture."""
        self._check_time(now)
        self._migrate_legacy_through(now.date())

    def iter_day(self, day: date) -> list[Path]:
        """Return the day's daylight originals in capture order."""
        slots = sorted(self._frame_paths(self.originals / day.isoformat()))
        if not slots or self.daylight is None:
            return [path for _, path in slots]
        sunrise, sunset = self.daylight(day)
        self._check_time(sunrise)
        self._check_time(sunset)
        first, stop = sunrise.timestamp(), sunset.timestamp()
        return [path for slot, path in slots if first <= slot < stop]

    def recovered_frames(self, day: date) -> list[Path]:
        """Read an ordered, published day without assigning capture timestamps."""
        folder = self.recovered / day.isoformat()
        if folder.is_symlink():
            raise ArchiveError(f"recovery directory is a symlink: {folder}")
        if not folder.exists():
            return []
        try:
            manifest = folder / "manifest.json"
            if manifest.is_symlink():
                raise ValueError("manifest is a symlink")
            data = json.loads(manifest.read_text())
            first, last = data["first_index"], data["last_index"]
            if not (type(first) is int and type(last) is int and 0 <= first <= last < MAX_LEGACY_FRAMES):
                raise ValueError("invalid frame indices")
            frames = [folder / f"frame-{index:03d}.jpg" for index in range(first, last + 1)]
            if any(path.is_symlink() or not path.is_file() for path in [*frames, folder / "near-noon.jpg"]):
                raise ValueError("recovered frames are missing or invalid")
            return frames
        except (OSError, ValueError, KeyError, TypeError) as err:
            raise ArchiveError(f"Invalid recovered day {day}: {err}") from err

    def day_inventory(self, today: date, endpoints: set[date] | None = None) -> tuple[dict[str, int], list[str]]:
        """List available dates with provenance, preferring daylight originals."""
        if any(root.is_symlink() or not root.is_dir() for root in (self.originals, self.recovered)):
            raise ArchiveError("The photo archive is unavailable.")
        oldest = today - timedelta(days=ORIGINAL_RETENTION_DAYS)
        days = endpoints if endpoints is not None else {
            day for root in (self.originals, self.recovered)
            for day, _ in self._dated_directories(root)
        }
        counts = {}
        recovered_days = []
        for day in sorted(days):
            if not oldest <= day <= today:
                continue
            frames = self.iter_day(day)
            if not frames:
                frames = self.recovered_frames(day)
                if frames:
                    recovered_days.append(day.isoformat())
            if frames:
                counts[day.isoformat()] = len(frames)
        return counts, recovered_days

    def select_range(self, start: datetime, end: datetime, *, daily: bool = False) -> list[str]:
        """Return the selected daylight frames in playback order, as paths inside the archive."""
        try:
            self._check_time(start)
            self._check_time(end)
        except ValueError as exc:
            raise ArchiveError(str(exc)) from exc
        first, last = start.timestamp(), end.timestamp()
        if first > last:
            raise ArchiveError("the start must be at or before the end")
        date_difference = (end.date() - start.date()).days
        if date_difference > ORIGINAL_RETENTION_DAYS:
            raise ArchiveError(f"the start and end dates must be within {ORIGINAL_RETENTION_DAYS} days")
        for path in (self.originals, self.recovered, self.custom, self.destination(EXPORT, "")):
            if path.is_symlink():
                raise ArchiveError(f"archive path is a symlink: {path}")
        frames = []
        try:
            for offset in range(date_difference + 1):
                day = start.date() + timedelta(days=offset)
                originals = self.iter_day(day)
                selected = [path for path in originals
                            if first <= int(path.name.split("_", 1)[0]) <= last]
                if originals:
                    if daily and selected:
                        frames.append(min(selected, key=self._distance_from_noon))
                    else:
                        frames.extend(selected)
                    continue
                # Legacy callers may supply times. Recovered videos carry no
                # timestamps, so include them only for whole calendar days.
                if ((day == start.date() and start.time() != time.min)
                        or (day == end.date() and end.time() < time(23, 59, 59))):
                    continue
                recovered = self.recovered_frames(day)
                if recovered:
                    frames.extend([self.recovered / day.isoformat() / "near-noon.jpg"] if daily else recovered)
            if not frames:
                raise ArchiveError("there are no daylight originals in the selected range")
            if self.output_limit() < sum(path.stat().st_size for path in frames):
                raise DiskSpaceLow("there is not enough space to render this range and keep 5 GiB free")
        except OSError as exc:
            raise ArchiveError(f"could not select photos: {exc}") from exc
        return self._inside(frames)

    def _inside(self, frames: list[Path]) -> list[str]:
        for source in frames:
            if source.is_symlink() or source.parent.is_symlink():
                raise ArchiveError(f"source frame is a symlink: {source}")
        return [source.relative_to(self.work_dir).as_posix() for source in frames]

    def output_limit(self) -> int:
        """Return how large a new video may be without using the free space reserve."""
        limit = shutil.disk_usage(self.media_dir).free - MIN_FREE_BYTES - VIDEO_OVERHEAD_BYTES
        if limit <= 0:
            raise DiskSpaceLow("a new video would leave less than 5 GiB free")
        return limit

    def destination(self, kind: str, target: str) -> Path:
        return {EXPORT: self.custom / "Latest.mp4",
                DAILY: self.daily / f"{target}.mp4",
                GROWTH: self.growth / "Plant growth.mp4"}[kind]

    def new_video_file(self, kind: str, target: str, size: int) -> Path:
        """Create a private file beside the published video for one of this size."""
        if size > self.output_limit() + VIDEO_OVERHEAD_BYTES:
            raise DiskSpaceLow("the finished video would leave less than 5 GiB free")
        fd, name = tempfile.mkstemp(prefix=".wittcam-", suffix=".tmp",
                                    dir=self.destination(kind, target).parent)
        os.close(fd)
        return Path(name)

    def publish(self, kind: str, target: str, photos: list[str], video: Path, sha256: str) -> None:
        """Replace the public video with a verified one. The file must already be synced to disk."""
        destination = self.destination(kind, target)
        with self._publication:
            if destination.is_symlink():
                raise ArchiveError(f"archive path is a symlink: {destination}")
            os.replace(video, destination)
            self._sync_directory(destination.parent)
            if kind == DAILY:
                day = date.fromisoformat(target)
                marker = self.verified / f"{target}.sha256"
                self._atomic_bytes(marker, sha256.encode())
                self._verified_stats[day] = self._file_stat(destination), self._file_stat(marker)
                self._keep_noon_photo(day, [self.work_dir / photo for photo in photos])
            elif kind == GROWTH:
                self._atomic_bytes(self.work_dir / "growth-signature", target.encode())

    def stop_recovery(self) -> None:
        """Stop reading legacy videos when this archive is unloaded."""
        self._recovery_stopped.set()

    def _check_running(self) -> None:
        if self._recovery_stopped.is_set():
            raise ArchiveError("archive maintenance stopped because WittCam is unloading")

    def _run(
        self, command: list[str], operation: str, *, timeout: int = FFMPEG_TIMEOUT_SECONDS
    ) -> subprocess.CompletedProcess:
        self._check_running()
        deadline = monotonic() + timeout
        try:
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as process:
                try:
                    while True:
                        self._check_running()
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise ArchiveError(f"ffmpeg {operation} timed out after {timeout} seconds")
                        try:
                            stdout, stderr = process.communicate(timeout=min(1, remaining))
                        except subprocess.TimeoutExpired:
                            continue
                        break
                finally:
                    if process.poll() is None:
                        process.kill()
        except OSError as exc:
            raise ArchiveError(f"ffmpeg {operation} failed: {exc}") from exc
        self._check_running()
        if process.returncode:
            detail = stderr.decode(errors="replace").strip()
            raise ArchiveError(f"ffmpeg {operation} failed: {detail}")
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    @staticmethod
    def _file_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _file_stat(path: Path) -> tuple[int, ...]:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _check_verified(self, day: date, output: Path, marker: Path) -> None:
        if not output.is_file() or output.is_symlink() or marker.is_symlink():
            raise ArchiveError(f"verified daily video is missing or changed: {output}")
        stats = self._file_stat(output), self._file_stat(marker)
        if self._verified_stats.get(day) != stats:
            if self._file_hash(output).encode() != marker.read_bytes():
                raise ArchiveError(f"verified daily video is missing or changed: {output}")
            self._verified_stats[day] = stats

    @staticmethod
    def _distance_from_noon(path: Path) -> int:
        # The name carries local clock time separately from its epoch sort key.
        clock = path.stem.split("_", 1)[1]
        seconds = int(clock[:2]) * 3600 + int(clock[2:4]) * 60 + int(clock[4:6])
        return abs((seconds - 12 * 3600) * 1_000_000 + int(clock[6:12]))

    def _keep_noon_photo(self, day: date, frames: list[Path]) -> None:
        nearest = min(frames, key=self._distance_from_noon)
        if self._distance_from_noon(nearest) <= 2 * 3600 * 1_000_000:
            self._atomic_bytes(self.noon / f"{day.isoformat()}.jpg", nearest.read_bytes())

    def _schedule_day(self, day: date, queue: JobQueue) -> None:
        """Queue the day's video, unless a verified one is already published."""
        noon = self.noon / f"{day.isoformat()}.jpg"
        marker = self.verified / f"{day.isoformat()}.sha256"
        with self._publication:
            verified = marker.exists() or marker.is_symlink()
            if verified:
                self._check_verified(day, self.destination(DAILY, day.isoformat()), marker)
                if noon.exists():
                    return
            frames = self.iter_day(day)
            if not frames:
                return
            if verified:
                self._keep_noon_photo(day, frames)
                return
            # A photo from an earlier failed attempt could be corrupt.
            noon.unlink(missing_ok=True)
            try:
                queue.add(DAILY, day.isoformat(), ALL_PHOTOS_FPS, self._inside(frames))
            except JobExists:
                pass

    def schedule_growth(self, today: date, queue: JobQueue) -> None:
        """Queue the plant growth video if the photos that belong in it have changed."""
        selected = []
        for photo in sorted(self.noon.glob("*.jpg")):
            try:
                day = date.fromisoformat(photo.stem)
            except ValueError:
                continue
            if today - timedelta(days=56) <= day < today:
                selected.append(photo)
        marker = self.work_dir / "growth-signature"
        output = self.destination(GROWTH, "")
        with self._publication:
            if not selected:
                queue.drop_growth()
                output.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                return
            digest = hashlib.sha256()
            for photo in selected:
                digest.update(photo.name.encode())
            signature = digest.hexdigest()
            if output.exists() and marker.exists() and marker.read_text() == signature:
                queue.drop_growth()
                return
            try:
                queue.add(GROWTH, signature, ONE_PHOTO_A_DAY_FPS, self._inside(selected))
            except JobExists:
                pass

    def _recover_day(self, day: date) -> None:
        """Recover the bright portion of a verified legacy video, in frame order."""
        destination = self.recovered / day.isoformat()
        if self.recovered_frames(day):
            return
        video = self.daily / f"{day}.mp4"
        marker = self.verified / f"{day}.sha256"
        noon = self.noon / f"{day}.jpg"
        if noon.is_symlink() or not noon.is_file():
            raise ArchiveError(f"missing retained near-noon photo for {day}")
        self._check_verified(day, video, marker)
        source_hash = marker.read_text()
        command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror",
                   "-threads", "1", "-i", str(video), "-map", "0:v:0",
                   "-vf", "scale=1:1,format=gray", "-frames:v", str(MAX_LEGACY_FRAMES + 1),
                   "-f", "rawvideo", "-"]
        brightness = self._run(command, "measure legacy footage").stdout
        if not 0 < len(brightness) <= MAX_LEGACY_FRAMES:
            raise ArchiveError(f"unexpected legacy frame count for {day}")
        bright = [index for index, value in enumerate(brightness) if value >= RECOVERY_BRIGHTNESS]
        if not bright:
            raise ArchiveError(f"no bright frames in the verified video for {day}")
        first, last = bright[0], bright[-1]
        count = last - first + 1
        if shutil.disk_usage(self.recovered).free < MIN_FREE_BYTES + count * RECOVERY_FRAME_BUDGET:
            raise DiskSpaceLow("not enough free space to recover legacy footage")
        with tempfile.TemporaryDirectory(prefix=".recover-", dir=self.recovered) as scratch:
            stage = Path(scratch) / "day"
            stage.mkdir()
            self._run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror",
                       "-threads", "1", "-filter_threads", "1", "-i", str(video),
                       "-map", "0:v:0", "-vf", f"trim=start_frame={first}:end_frame={last + 1}",
                       "-fps_mode", "passthrough", "-q:v", "2", "-start_number", str(first),
                       str(stage / "frame-%03d.jpg")], "extract recovered frames")
            if len(list(stage.iterdir())) != count:
                raise ArchiveError(f"recovery decoded an unexpected number of frames for {day}")
            for index in range(first, last + 1):
                self._check_running()
                path = stage / f"frame-{index:03d}.jpg"
                with Image.open(path) as image:
                    if image.format != "JPEG":
                        raise ArchiveError(f"invalid recovered JPEG for {day}")
                    image.load()
                with path.open("rb") as handle:
                    os.fsync(handle.fileno())
            with Image.open(noon) as image:
                if image.format != "JPEG":
                    raise ArchiveError(f"invalid retained near-noon photo for {day}")
                image.load()
            self._atomic_bytes(stage / "near-noon.jpg", noon.read_bytes())
            self._check_verified(day, video, marker)
            if source_hash != marker.read_text():
                raise ArchiveError(f"legacy source changed during recovery for {day}")
            if shutil.disk_usage(self.recovered).free < MIN_FREE_BYTES:
                raise DiskSpaceLow("legacy recovery would use the free space reserve")
            self._atomic_bytes(stage / "manifest.json", json.dumps({
                "source": video.name, "source_sha256": source_hash,
                "near_noon_sha256": self._file_hash(stage / "near-noon.jpg"),
                "first_index": first, "last_index": last,
                "brightness_threshold": RECOVERY_BRIGHTNESS,
                "capture_times": None,
            }, indent=2).encode())
            self._check_running()
            self._sync_directory(stage)
            os.rename(stage, destination)
            self._sync_directory(self.recovered)
        _LOGGER.info("Recovered %s: %d frames from verified video SHA-256 %s", day, count, source_hash)

    def _expire_originals(self, today: date, needed: set[str]) -> None:
        """Delete frames after a year, but keep a day that an unfinished video still needs.

        When space runs out, new photos matter more than a video that is a year late.
        """
        if today == self._last_original_prune:
            return
        if shutil.disk_usage(self.originals).free < MIN_FREE_BYTES:
            needed = set()
        cutoff = today - timedelta(days=ORIGINAL_RETENTION_DAYS)
        for day, folder in self._dated_directories(self.originals):
            if day >= cutoff:
                break
            if f"originals/{folder.name}" in needed:
                continue
            for _, frame in self._frame_paths(folder):
                legacy = self.frames / folder.name / frame.name
                if not legacy.exists() and not legacy.is_symlink():
                    frame.unlink()
            self._remove_empty(folder)
        for day, folder in self._dated_directories(self.recovered):
            if day >= cutoff:
                break
            if f"recovered/{folder.name}" not in needed:
                shutil.rmtree(folder)
        self._last_original_prune = today

    def maintain(self, now: datetime, queue: JobQueue) -> None:
        """Queue missing videos, recover legacy days and delete what is past its retention."""
        self._check_time(now)
        self._check_running()
        today = now.date()
        failures = []
        incomplete_days = set()
        migration_unavailable = False
        days_to_render = [today - timedelta(days=offset) for offset in range(DAILY_RETENTION_DAYS, 0, -1)]
        try:
            self._migrate_legacy_through(today - timedelta(days=1))
        except _LegacyMigrationError as exc:
            failures.append(str(exc))
            incomplete_days = exc.incomplete_days
            days_to_render = [day for day in days_to_render if day not in incomplete_days]
        except LegacyFrameConflict as exc:
            failures.append(str(exc))
        except OSError as exc:
            failures.append(str(exc))
            days_to_render = []
            migration_unavailable = True
        cutoff = today - timedelta(days=DAILY_RETENTION_DAYS)
        queue.drop_daily_before(cutoff.isoformat())
        for day in days_to_render:
            self._check_running()
            try:
                self._schedule_day(day, queue)
            except (ArchiveError, OSError) as exc:
                failures.append(f"{day}: {exc}")
        self._check_running()
        # A legacy recording with a retained noon JPEG may have been created
        # before originals were kept. Recover it before its daily video expires.
        failed_recovery = set()
        for marker in sorted(self.verified.glob("*.sha256")):
            try:
                day = date.fromisoformat(marker.stem)
            except ValueError:
                continue
            if (day.isoformat() != marker.stem
                    or not today - timedelta(days=ORIGINAL_RETENTION_DAYS) <= day < today
                    or self.iter_day(day)
                    or not (self.noon / f"{day}.jpg").exists()):
                continue
            if migration_unavailable or day in incomplete_days:
                failed_recovery.add(day)
                continue
            try:
                self._recover_day(day)
            except (ArchiveError, OSError, ValueError) as exc:
                failed_recovery.add(day)
                failures.append(f"recovery {day}: {exc}")
        self._check_running()
        for video in self.daily.glob("*.mp4"):
            try:
                day = date.fromisoformat(video.stem)
            except ValueError:
                continue
            if day < cutoff and day not in failed_recovery:
                video.unlink()
                (self.verified / f"{day.isoformat()}.sha256").unlink(missing_ok=True)
                self._verified_stats.pop(day, None)
        try:
            self._expire_originals(today, queue.photo_folders())
        except OSError as exc:
            failures.append(f"original retention: {exc}")
        try:
            self.schedule_growth(today, queue)
        except (ArchiveError, OSError) as exc:
            failures.append(f"plant growth: {exc}")
        if failures:
            raise ArchiveError("archive maintenance failed: " + "; ".join(failures))

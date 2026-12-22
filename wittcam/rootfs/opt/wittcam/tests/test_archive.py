"""Local archive tests; no Home Assistant or deployment required."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import archive
from jobs import DAILY, EXPORT, GROWTH, JobQueue


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "work"
        self.media = self.root / "media"
        disk_usage = patch.object(archive.shutil, "disk_usage", return_value=SimpleNamespace(free=10 * 1024**3))
        self.disk_usage = disk_usage.start()
        self.addCleanup(disk_usage.stop)
        self.archive = archive.Archive(self.work, self.media)
        self.queue = JobQueue(self.work / "queue.sqlite3")
        self.addCleanup(self.queue.close)
        self.now = datetime(2026, 4, 3, 12, tzinfo=timezone.utc)

    def _legacy_frame(self, when, content):
        folder = self.archive.frames / when.date().isoformat()
        folder.mkdir(exist_ok=True)
        path = folder / f"{int(when.timestamp()):020d}_{when:%H%M%S%f}.jpg"
        path.write_bytes(content)
        return path

    def _maintain(self, now, target=None):
        (target or self.archive).maintain(now, self.queue)

    def _queued(self):
        """Return what waits to be rendered, as (kind, target, fps, photo contents)."""
        return [(job.kind, job.target if job.kind == DAILY else "", job.fps,
                 [(self.work / photo).read_bytes() for photo in job.photos])
                for job in self.queue._select("ORDER BY created")]

    def _render_all(self, target=None):
        """Publish every queued video, as the dispatcher does, and return their kinds."""
        target = target or self.archive
        kinds = []
        while (job := self.queue.claim(0)) is not None:
            video = target.new_video_file(job.kind, job.target, 5)
            video.write_bytes(b"video")
            target.publish(job.kind, job.target, job.photos, video, target._file_hash(video))
            kinds.append(job.kind)
            if job.kind == DAILY:
                target.schedule_growth(self.now.date() + timedelta(days=1), self.queue)
            self.queue.finish(job.id)
        return kinds

    def test_restart_keeps_one_capture_per_five_minute_slot(self):
        self.archive.store_frame(self.now, b"first")
        restarted = archive.Archive(self.work, self.media)
        restarted.store_frame(self.now + timedelta(minutes=3), b"second")
        self.assertEqual([p.read_bytes() for p in restarted.iter_day(self.now.date())], [b"first"])
        self.assertFalse(list(restarted.frames.glob("*/*.jpg")))
        self.disk_usage.assert_called_once_with(restarted.originals)

    def test_disk_guard_leaves_five_gib_after_writing_the_jpeg(self):
        self.disk_usage.return_value.free = archive.MIN_FREE_BYTES + 2
        self.archive.store_frame(self.now, b"ok")
        self.disk_usage.return_value.free -= 2
        with self.assertRaises(archive.DiskSpaceLow):
            self.archive.store_frame(self.now + timedelta(minutes=5), b"too large")
        self.assertEqual([p.read_bytes() for p in self.archive.iter_day(self.now.date())], [b"ok"])

    def test_initial_migration_imports_today_and_preserves_conflicting_copies(self):
        prior = self.now - timedelta(days=1)
        same = self._legacy_frame(prior, b"identical")
        self.archive.store_frame(prior, b"identical")
        conflict = self._legacy_frame(self.now, b"legacy frame")
        self.archive.store_frame(self.now, b"primary frame")
        later = self._legacy_frame(self.now + timedelta(minutes=5), b"later frame")

        for _ in range(2):
            with self.assertRaisesRegex(archive.LegacyFrameConflict, conflict.name):
                self.archive.migrate_legacy(self.now)
            self.assertEqual(conflict.read_bytes(), b"legacy frame")
            originals = self.archive.iter_day(self.now.date())
            self.assertEqual([p.read_bytes() for p in originals], [b"primary frame", b"later frame"])
            self.assertEqual(self.archive.iter_day(prior.date())[0].read_bytes(), b"identical")
            self.assertFalse(same.exists())
            self.assertFalse(later.exists())

    def test_migration_retries_if_links_cannot_be_synced(self):
        legacy = self._legacy_frame(self.now, b"original bytes")
        with patch.object(self.archive, "_sync_directory", side_effect=OSError("disk error")):
            with self.assertRaisesRegex(archive.ArchiveError, "disk error"):
                self.archive.migrate_legacy(self.now)
        self.assertEqual(legacy.read_bytes(), b"original bytes")
        self.archive.migrate_legacy(self.now)
        self.assertFalse(legacy.exists())
        self.assertEqual(self.archive.iter_day(self.now.date())[0].read_bytes(), b"original bytes")

    def test_migration_retains_first_capture_in_current_slot(self):
        self._legacy_frame(self.now, b"legacy capture")
        self._maintain(self.now)
        self.assertEqual(self.archive.iter_day(self.now.date()), [])
        self.archive.migrate_legacy(self.now)
        self.archive.store_frame(self.now + timedelta(minutes=1), b"restart capture")
        self.assertEqual(self.archive.iter_day(self.now.date())[0].read_bytes(), b"legacy capture")

    def test_partial_migration_defers_daily_video_until_retry(self):
        old = self.now - timedelta(days=1)
        self._legacy_frame(old, b"copied")
        unreadable = self._legacy_frame(old + timedelta(minutes=5), b"retried")
        self._legacy_frame(self.now, b"healthy")
        rollover = self.now + timedelta(days=1)
        link = os.link

        def fail_one_link(source, target):
            if source == unreadable:
                raise PermissionError("could not copy the frame")
            link(source, target)

        with patch.object(archive.os, "link", side_effect=fail_one_link):
            with self.assertRaisesRegex(archive.ArchiveError, "could not copy the frame"):
                self._maintain(rollover)
        healthy = (DAILY, str(self.now.date()), 12, [b"healthy"])
        self.assertEqual(self._queued(), [healthy])
        self._maintain(rollover)
        self.assertEqual(self._queued(),
                         [healthy, (DAILY, str(old.date()), 12, [b"copied", b"retried"])])

    def test_retention_selection_and_repeated_maintenance(self):
        for hour, body in ((9, b"nine"), (11, b"eleven"), (12, b"noon"), (15, b"fifteen")):
            self.archive.store_frame(self.now.replace(hour=hour), body)
        old = self.archive.daily / "2026-03-04.mp4"
        old.write_bytes(b"old")
        cutoff = self.archive.daily / "2026-03-05.mp4"
        cutoff.write_bytes(b"cutoff")
        ancient_photo = self.archive.noon / "2025-01-01.jpg"
        ancient_photo.write_bytes(b"retain")
        tomorrow = self.now + timedelta(days=1)
        for _ in range(2):
            self._maintain(tomorrow)
            self.assertEqual(self._queued(), [
                (DAILY, "2026-04-03", 12, [b"nine", b"eleven", b"noon", b"fifteen"])])
        self.assertEqual(self._render_all(), [DAILY, GROWTH])
        self._maintain(tomorrow)
        self.assertEqual(self._queued(), [])
        self.assertEqual((self.archive.noon / "2026-04-03.jpg").read_bytes(), b"noon")
        self.assertTrue(ancient_photo.exists())
        self.assertFalse(old.exists())
        self.assertTrue(cutoff.exists())
        self.assertEqual(len(self.archive.iter_day(self.now.date())), 4)

    def test_a_day_that_waited_too_long_is_dropped(self):
        self.archive.store_frame(self.now, b"photo")
        self._maintain(self.now + timedelta(days=30))
        self.assertEqual(len(self._queued()), 1)
        self._maintain(self.now + timedelta(days=31))
        self.assertEqual(self._queued(), [])

    def test_growth_follows_each_new_day(self):
        for day in range(3):
            self.archive.store_frame(self.now - timedelta(days=day), b"%d" % day)
        tomorrow = self.now + timedelta(days=1)
        self._maintain(tomorrow)
        # The growth video waits for all days, so it is rendered once.
        self.assertEqual(self._render_all(), [DAILY, DAILY, DAILY, GROWTH])
        (self.archive.noon / "2026-04-02.jpg").unlink()
        self.archive.schedule_growth(tomorrow.date(), self.queue)
        self.assertEqual(self._queued(), [(GROWTH, "", 4, [b"2", b"0"])])
        # The next maintenance restores the photo, and the published video fits again.
        self._maintain(tomorrow)
        self.assertEqual(self._queued(), [])
        self.assertTrue((self.archive.noon / "2026-04-02.jpg").exists())

    def test_originals_expire_after_365_completed_days(self):
        expired = self.now - timedelta(days=366)
        boundary = self.now - timedelta(days=365)
        self.archive.store_frame(expired, b"expired")
        self.archive.store_frame(boundary, b"keep")
        old_folder = self.archive.originals / str(expired.date())
        unknown = old_folder / "keep.jpg"
        unknown.write_bytes(b"unknown")
        target = self.archive.iter_day(boundary.date())[0]
        symlink = old_folder / target.name
        symlink.symlink_to(target)
        stray_day = self.archive.originals / str(expired.date() - timedelta(days=1))
        stray_day.symlink_to(target.parent, target_is_directory=True)

        self._maintain(self.now)
        self.assertEqual(self._queued(), [])
        self.assertEqual(self.archive.iter_day(expired.date()), [])
        self.assertEqual(self.archive.iter_day(boundary.date()), [target])
        self.assertEqual(unknown.read_bytes(), b"unknown")
        self.assertTrue(symlink.is_symlink())
        self.assertTrue(stray_day.is_symlink())
        self.assertEqual(target.read_bytes(), b"keep")

    def test_retention_preserves_expired_original_with_legacy_conflict(self):
        expired = self.now - timedelta(days=366)
        self.archive.store_frame(expired, b"original frame")
        legacy = self._legacy_frame(expired, b"conflicting frame")
        with self.assertRaisesRegex(archive.ArchiveError, "legacy frames conflict"):
            self._maintain(self.now)
        self.assertEqual(legacy.read_bytes(), b"conflicting frame")
        self.assertEqual(self.archive.iter_day(expired.date())[0].read_bytes(), b"original frame")

    def test_daylight_uses_epoch_slot_for_legacy_and_new_originals(self):
        sunrise = self.now.replace(hour=6)
        sunset = self.now.replace(hour=18)
        tz = timezone(timedelta(hours=9))
        def daylight(day):
            return sunrise.astimezone(tz), sunset.astimezone(tz)
        self.archive = archive.Archive(self.work, self.media, daylight=daylight)
        self._legacy_frame(sunrise - timedelta(minutes=5), b"dark morning")
        self._legacy_frame(sunrise, b"sunrise")
        self.archive.store_frame(self.now, b"daytime")
        self.archive.store_frame(sunset - timedelta(minutes=1), b"before sunset")
        self._legacy_frame(sunset, b"sunset")
        self.archive.migrate_legacy(self.now)

        expected = [b"sunrise", b"daytime", b"before sunset"]
        self.assertEqual([p.read_bytes() for p in self.archive.iter_day(self.now.date())], expected)
        self.assertEqual(len(list(self.archive.originals.glob("*/*.jpg"))), 5)
        self._maintain(self.now + timedelta(days=1))
        self.assertEqual(self._queued(), [(DAILY, "2026-04-03", 12, expected)])

    def test_night_only_day_makes_no_video(self):
        def daylight(day):
            return self.now.replace(hour=6), self.now.replace(hour=18)

        self.archive = archive.Archive(self.work, self.media, daylight=daylight)
        self._legacy_frame(self.now.replace(hour=1), b"night frame")
        self._maintain(self.now + timedelta(days=1))
        self.assertEqual(self._queued(), [])
        self.assertEqual(self.archive.iter_day(self.now.date()), [])
        self.assertEqual(len(list(self.archive.originals.glob("*/*.jpg"))), 1)

    def _select(self, start, end, **options):
        photos = self.archive.select_range(start, end, **options)
        return [(self.work / photo).read_bytes() for photo in photos]

    def test_custom_range_includes_exact_afternoon_bounds_and_excludes_night(self):
        sunrise = self.now.replace(hour=6)
        sunset = self.now.replace(hour=15, minute=5)

        def daylight(day):
            return sunrise, sunset

        self.archive = archive.Archive(self.work, self.media, daylight=daylight)
        start = self.now.replace(hour=13)
        end = self.now.replace(hour=15)
        for when, body in ((start - timedelta(minutes=5), b"before"), (start, b"first"),
                           (end, b"last"), (sunset, b"night")):
            self.archive.store_frame(when, body)
        self.assertEqual(self._select(start, end), [b"first", b"last"])
        self.assertEqual(self._select(start, sunset), [b"first", b"last"])

    def test_custom_range_daily_uses_noon_near_each_nonempty_date(self):
        earlier = self.now - timedelta(days=2)
        for when, body in ((earlier, b"out of range noon"), (earlier.replace(hour=14), b"first afternoon"),
                           (earlier.replace(hour=15), b"later afternoon"), (self.now.replace(hour=9), b"early morning"),
                           (self.now.replace(hour=11), b"last morning"), (self.now, b"out of range noon")):
            self.archive.store_frame(when, body)
        start = earlier.replace(hour=13)
        end = self.now.replace(hour=11)
        self.assertEqual(self._select(start, end),
                         [b"first afternoon", b"later afternoon", b"early morning", b"last morning"])
        self.assertEqual(self._select(start, end, daily=True), [b"first afternoon", b"last morning"])

    def test_custom_range_distinguishes_repeated_dst_hour(self):
        zone = ZoneInfo("America/Los_Angeles")
        earlier = datetime.fromisoformat("2026-11-01T01:30:00-07:00").astimezone(zone)
        later = datetime.fromisoformat("2026-11-01T01:15:00-08:00").astimezone(zone)
        self.archive.store_frame(earlier, b"first offset")
        self.archive.store_frame(later, b"second offset")
        self.assertEqual(self._select(earlier, later), [b"first offset", b"second offset"])
        self.assertEqual(self._select(later, later), [b"second offset"])
        with self.assertRaisesRegex(archive.ArchiveError, "start must be at or before"):
            self._select(later, earlier)

    def test_custom_range_invalid_or_empty_requests_fail(self):
        with self.assertRaisesRegex(archive.ArchiveError, "timezone-aware"):
            self._select(self.now.replace(tzinfo=None), self.now)
        with self.assertRaisesRegex(archive.ArchiveError, "within 365 days"):
            self._select(self.now, self.now + timedelta(days=366))
        with self.assertRaisesRegex(archive.ArchiveError, "no daylight originals"):
            self._select(self.now, self.now + timedelta(days=365))

    def test_custom_range_reserves_disk_space_for_jpeg_bytes(self):
        self.archive.store_frame(self.now, b"JPEG")
        self.disk_usage.return_value.free = archive.MIN_FREE_BYTES + archive.VIDEO_OVERHEAD_BYTES + 3
        with self.assertRaises(archive.DiskSpaceLow):
            self._select(self.now, self.now)
        self.disk_usage.return_value.free += 1
        self.assertEqual(self._select(self.now, self.now), [b"JPEG"])

    def test_a_finished_video_may_not_use_the_free_space_reserve(self):
        self.disk_usage.return_value.free = archive.MIN_FREE_BYTES + archive.VIDEO_OVERHEAD_BYTES + 3
        self.assertEqual(self.archive.output_limit(), 3)
        with self.assertRaises(archive.DiskSpaceLow):
            self.archive.new_video_file(EXPORT, "", 4 + archive.VIDEO_OVERHEAD_BYTES)
        self.assertEqual(list(self.archive.custom.iterdir()), [])
        self.disk_usage.return_value.free -= 3
        with self.assertRaises(archive.DiskSpaceLow):
            self.archive.output_limit()

    def test_symlinks_are_neither_read_nor_replaced(self):
        output = self.archive.custom / "Latest.mp4"
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"outside file")
        self.archive.store_frame(self.now, b"JPEG")
        photos = self.archive.select_range(self.now, self.now)
        video = self.archive.new_video_file(EXPORT, "", 5)
        output.symlink_to(outside)
        with self.assertRaisesRegex(archive.ArchiveError, "symlink"):
            self._select(self.now, self.now)
        with self.assertRaisesRegex(archive.ArchiveError, "symlink"):
            self.archive.publish(EXPORT, "", photos, video, "")
        self.assertTrue(output.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside file")

    def test_custom_range_restart_cleans_private_output_temp_files(self):
        temporary = self.archive.custom / ".wittcam-old.tmp"
        temporary.write_bytes(b"interrupted output")
        output = self.archive.custom / "Latest.mp4"
        output.write_bytes(b"previous video")
        archive.Archive(self.work, self.media)
        self.assertFalse(temporary.exists())
        self.assertEqual(output.read_bytes(), b"previous video")

    def test_unverified_existing_daily_video_is_rendered_again(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"truncated")
        # Simulate a photo left by an earlier failed archive attempt.
        noon = self.archive.noon / "2026-04-03.jpg"
        noon.write_bytes(b"poison")
        self._maintain(self.now + timedelta(days=1))
        self.assertFalse(noon.exists())
        self.assertEqual(output.read_bytes(), b"truncated")
        self._render_all()
        self.assertEqual(output.read_bytes(), b"video")
        self.assertEqual(noon.read_bytes(), b"original")
        self.assertEqual(len(self.archive.iter_day(self.now.date())), 1)

    def test_matching_verified_video_is_hashed_once_after_restart(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"verified")
        (self.archive.verified / "2026-04-03.sha256").write_text(self.archive._file_hash(output))
        restarted = archive.Archive(self.work, self.media)
        rollover = self.now + timedelta(days=1)

        with patch.object(restarted, "_file_hash", wraps=restarted._file_hash) as file_hash:
            self._maintain(rollover, restarted)
            self._maintain(rollover, restarted)
            file_hash.assert_called_once_with(output)
            # Only the growth video is missing. The day keeps its verified one.
            self.assertEqual(self._queued(), [(GROWTH, "", 4, [b"original"])])
            output.write_bytes(b"modified")
            with self.assertRaisesRegex(archive.ArchiveError, "missing or changed"):
                self._maintain(rollover, restarted)
            self.assertEqual(file_hash.call_count, 2)
        self.assertEqual(output.read_bytes(), b"modified")

    def test_changed_previously_verified_daily_video_preserves_frames(self):
        self.archive.store_frame(self.now, b"original")
        output = self.archive.daily / "2026-04-03.mp4"
        output.write_bytes(b"truncated")
        (self.archive.verified / "2026-04-03.sha256").write_text("old hash")
        restarted = archive.Archive(self.work, self.media)
        with self.assertRaises(archive.ArchiveError):
            self._maintain(self.now + timedelta(days=1), restarted)
        self.assertEqual(len(restarted.iter_day(self.now.date())), 1)

    def test_ffmpeg_timeout_is_reported(self):
        with self.assertRaisesRegex(archive.ArchiveError, "timed out"):
            self.archive._run([sys.executable, "-c", "import time; time.sleep(60)"], "encode", timeout=1)

    def test_growth_expires_but_photos_remain(self):
        old_photo = self.archive.noon / "2026-02-01.jpg"
        old_photo.write_bytes(b"photo")
        output = self.archive.growth / "Plant growth.mp4"
        output.write_bytes(b"stale video")
        self.queue.add(GROWTH, "stale", 4, ["noon/2026-02-01.jpg"])
        self._maintain(self.now)
        self.assertEqual(self._queued(), [])
        self.assertTrue(old_photo.exists())
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()

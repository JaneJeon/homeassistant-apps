"""Recover legacy recordings without inventing capture timestamps."""

from datetime import datetime, time, timedelta, timezone
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import archive
from archive import Archive, ArchiveError
from jobs import JobQueue


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = Archive(self.root / "work", self.root / "media")
        self.queue = JobQueue(self.archive.work_dir / "queue.sqlite3")
        self.addCleanup(self.queue.close)
        self.today = datetime(2026, 4, 3, tzinfo=timezone.utc)
        self.day = self.today.date() - timedelta(days=1)
        self.video = self.archive.daily / f"{self.day}.mp4"
        self.noon = self.archive.noon / f"{self.day}.jpg"
        self.marker = self.archive.verified / f"{self.day}.sha256"
        self.frames = self.root / "fixtures"
        self.frames.mkdir()
        for index, color in enumerate([0, 100, 140, 120, 0]):
            Image.new("RGB", (32, 24), (color,) * 3).save(self.frames / f"{index}.jpg")
        self.noon.write_bytes((self.frames / "2.jpg").read_bytes())
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-xerror",
                "-framerate",
                "12",
                "-i",
                str(self.frames / "%d.jpg"),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(self.video),
            ],
            check=True,
        )
        self.marker.write_text(hashlib.sha256(self.video.read_bytes()).hexdigest())
        self.enterContext(patch.object(archive, "MIN_FREE_BYTES", 0))

    def test_recovery_and_mixed_export(self):
        source = self.video.read_bytes()
        self.archive.maintain(self.today, self.queue)
        frames = self.archive.recovered_frames(self.day)
        self.assertEqual(
            [f.name for f in frames],
            ["frame-001.jpg", "frame-002.jpg", "frame-003.jpg"],
        )
        self.assertEqual(self.archive.iter_day(self.day), [])
        self.assertEqual(self.video.read_bytes(), source)
        self.assertEqual(
            (frames[0].parent / "near-noon.jpg").read_bytes(), self.noon.read_bytes()
        )
        tomorrow = self.today.replace(hour=12)
        self.archive.store_frame(tomorrow, self.noon.read_bytes())
        counts, recovered = self.archive.day_inventory(self.today.date())
        self.assertEqual(counts, {str(self.day): 3, str(tomorrow.date()): 1})
        self.assertEqual(recovered, [str(self.day)])
        start = datetime.combine(self.day, time.min, timezone.utc)
        end = tomorrow.replace(hour=23, minute=59, second=59)
        def select(start, **options):
            photos = self.archive.select_range(start, end, **options)
            return [self.archive.work_dir / photo for photo in photos]

        original = self.archive.iter_day(tomorrow.date())
        self.assertEqual(select(start), frames + original)
        near_noon = frames[0].parent / "near-noon.jpg"
        self.assertEqual(select(start, daily=True), [near_noon, *original])
        self.assertEqual(select(start.replace(hour=12)), original)
        # Existing originals take priority if restored later.
        self.archive.store_frame(start.replace(hour=12), self.noon.read_bytes())
        self.assertEqual(self.archive.day_inventory(self.today.date())[1], [])

    def test_failure_is_atomic_and_preserves_expiring_source(self):
        later = self.today + timedelta(days=31)
        with patch.object(
            self.archive, "_run", side_effect=ArchiveError("interrupted")
        ):
            with self.assertRaisesRegex(ArchiveError, "recovery"):
                self.archive.maintain(later, self.queue)
        self.assertTrue(self.video.is_file())
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.archive.recovered_frames(self.day), [])
        self.assertFalse(list(self.archive.recovered.glob(".recover-*")))
        self.archive.maintain(later, self.queue)
        self.assertEqual(len(self.archive.recovered_frames(self.day)), 3)
        self.assertFalse(self.video.exists())
        self.assertFalse(self.marker.exists())
        restarted = Archive(self.archive.work_dir, self.archive.media_dir)
        self.assertEqual(len(restarted.recovered_frames(self.day)), 3)
        restarted.maintain(self.today + timedelta(days=366), self.queue)
        self.assertEqual(restarted.recovered_frames(self.day), [])
        self.assertTrue(self.noon.is_file())

    def test_hash_failure_does_not_create_recovered_day(self):
        self.video.write_bytes(b"changed")
        with self.assertRaisesRegex(ArchiveError, "missing or changed"):
            self.archive.maintain(self.today, self.queue)
        self.assertEqual(self.archive.recovered_frames(self.day), [])
        self.assertEqual(self.video.read_bytes(), b"changed")

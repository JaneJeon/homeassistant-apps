"""The render queue must survive anything that stops the app."""

import logging
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from jobs import DAILY, EXPORT, GROWTH, QUEUED, RUNNING, JobExists, JobGone, JobQueue


class JobQueueTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "queue"
        self.queue = self.open()

    def open(self):
        queue = JobQueue(self.path)
        self.addCleanup(queue.close)
        return queue

    def names(self):
        return [(job.kind, job.target) for job in self.queue._select("ORDER BY rowid")]

    def test_a_restart_keeps_the_exact_photos_and_progress(self):
        photos = ["recovered/2026-12-08/frame-001.jpg", "originals/2026-12-15/b.jpg"]
        self.queue.add(EXPORT, "x", 12, photos, {"interval": "Dec"}, job_id="x")
        job = self.queue.start_attempt(self.queue.claim(0), "manifest")
        self.queue.close()
        self.queue = self.open()
        again = self.queue.claim(0)
        self.assertEqual(again.photos, photos)
        self.assertEqual((again.id, again.fps, again.details), ("x", 12, {"interval": "Dec"}))
        self.assertEqual((again.state, again.attempt), (RUNNING, 1))
        self.assertEqual(again.manifest_sha256, job.manifest_sha256)

    def test_order_is_interrupted_then_exports_then_days_then_growth(self):
        self.queue.add(GROWTH, "signature", 4, ["noon/a.jpg"])
        self.queue.add(DAILY, "2026-12-01", 12, ["a"])
        self.queue.add(DAILY, "2026-12-02", 12, ["b"])
        first = self.queue.claim(0)
        self.assertEqual((first.target, first.state), ("2026-12-01", QUEUED))
        self.queue.add(EXPORT, "x", 12, ["c"], job_id="x")
        order = []
        while (job := self.queue.claim(0)) is not None:
            order.append(job.target)
            self.queue.finish(job.id)
        self.assertEqual(order, ["2026-12-01", "x", "2026-12-02", "signature"])

    def test_a_delayed_job_lets_others_pass(self):
        self.queue.add(DAILY, "2026-12-01", 12, ["a"])
        self.queue.add(DAILY, "2026-12-02", 12, ["b"])
        self.queue.requeue(self.queue.claim(0), not_before=100, failures=1, error="bad")
        self.assertEqual(self.queue.claim(99).target, "2026-12-02")
        self.queue.finish(self.queue.claim(99).id)
        self.assertIsNone(self.queue.claim(99))
        self.assertEqual(self.queue.next_due(), 100)
        delayed = self.queue.claim(100)
        self.assertEqual((delayed.failures, delayed.error), (1, "bad"))

    def test_the_same_day_is_queued_once_and_only_the_newest_growth_waits(self):
        self.queue.add(DAILY, "2026-12-01", 12, ["a"])
        with self.assertRaises(JobExists):
            self.queue.add(DAILY, "2026-12-01", 12, ["a", "b"])
        self.queue.finish(self.queue.claim(0).id)
        for signature in ("one", "two"):
            self.queue.add(GROWTH, signature, 4, [signature])
        self.assertEqual(self.names(), [(GROWTH, "two")])
        # One that already renders is still a better video than the published one.
        self.queue.claim(0)
        self.queue.add(GROWTH, "three", 4, ["three"])
        self.assertEqual(self.names(), [(GROWTH, "two"), (GROWTH, "three")])
        self.queue.drop_growth()
        self.assertEqual(self.names(), [(GROWTH, "two")])

    def test_cancelling(self):
        self.queue.add(EXPORT, "x", 12, ["a"], job_id="x")
        self.queue.add(DAILY, "2026-12-01", 12, ["a"], job_id="day")
        self.assertFalse(self.queue.cancel_export("day"))
        self.assertFalse(self.queue.cancel_export("other"))
        job = self.queue.claim(0)
        self.assertFalse(self.queue.cancel_export("x"))
        self.assertTrue(self.queue.holds("x"))
        self.assertTrue(self.queue.cancel_export("x", even_if_running=True))
        with self.assertRaises(JobGone):
            self.queue.start_attempt(job, "manifest")
        self.assertIsNone(self.queue.export())

    def test_days_past_their_retention_are_dropped_unless_they_render(self):
        for day in ("2026-11-01", "2026-11-02", "2026-12-01"):
            self.queue.add(DAILY, day, 12, [f"originals/{day}/a.jpg"])
        self.queue.claim(0)
        self.queue.drop_daily_before("2026-12-01")
        self.assertEqual(self.names(), [(DAILY, "2026-11-01"), (DAILY, "2026-12-01")])
        self.assertEqual(
            self.queue.photo_folders(), {"originals/2026-11-01", "originals/2026-12-01"}
        )

    def test_a_failed_change_changes_nothing(self):
        self.queue.add(GROWTH, "one", 4, ["one"])
        self.queue.add(DAILY, "2026-12-01", 12, ["a"], job_id="taken")
        with self.assertRaises(JobExists):
            self.queue.add(GROWTH, "two", 4, ["two"], job_id="taken")
        self.assertEqual(self.names(), [(GROWTH, "one"), (DAILY, "2026-12-01")])

    def test_an_unreadable_queue_is_set_aside(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.queue.add(DAILY, "2026-12-01", 12, ["a"] * 5000)
        self.queue.close()
        good = self.path.read_bytes()
        newer = sqlite3.connect(self.path)
        newer.execute("PRAGMA user_version = 9")
        newer.close()
        for name, content in (
            ("not a database", b"power cut" * 1000),
            ("torn", good[:5000] + bytes(3000) + good[8000:]),
            ("from a newer version", self.path.read_bytes()),
        ):
            with self.subTest(name):
                self.path.write_bytes(content)
                queue = self.open()
                self.assertIsNone(queue.claim(0))
                queue.add(DAILY, "2026-12-01", 12, ["a"])
                queue.close()
                aside = self.path.with_name("queue.unreadable")
                self.assertEqual(aside.read_bytes(), content)

    def test_a_disk_error_does_not_throw_the_queue_away(self):
        self.queue.add(DAILY, "2026-12-01", 12, ["a"])
        self.queue.close()
        with patch("jobs.sqlite3.connect", side_effect=sqlite3.OperationalError("disk I/O")):
            with self.assertRaises(sqlite3.OperationalError):
                JobQueue(self.path)
        self.assertEqual(self.open().claim(0).target, "2026-12-01")


if __name__ == "__main__":
    unittest.main()

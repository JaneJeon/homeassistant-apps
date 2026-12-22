"""Queue videos, send them to a renderer and publish them, with everything that can go wrong."""

import asyncio
from datetime import UTC, datetime, time, timedelta
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestServer

import archive as archive_module
from archive import Archive
import dispatcher as dispatcher_module
from dispatcher import Dispatcher
from fake_renderer import FakeRenderer, until
from jobs import EXPORT, JobQueue
from render_client import RenderClient


class Crash(BaseException):
    """The app dies here. Nothing after it runs."""


class RenderingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(archive_module, "MIN_FREE_BYTES", 0))
        for name, seconds in (
            ("POLL_SECONDS", 0.01),
            ("FIRST_RETRY_SECONDS", 0.02),
            ("LONGEST_RETRY_SECONDS", 0.05),
        ):
            self.enterContext(patch.object(dispatcher_module, name, seconds))
        self.renderer = FakeRenderer()
        self.server = TestServer(self.renderer.app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.now = datetime(2026, 4, 3, 12, tzinfo=UTC)
        self.task = None
        self.start_app()
        self.addAsyncCleanup(self.stop_app)

    def start_app(self):
        """Start as after a crash: only the files are left."""
        self.archive = Archive(self.root / "work", self.root / "media")
        self.queue = JobQueue(self.archive.work_dir / "queue.sqlite3")
        self.client = RenderClient(str(self.server.make_url("")), None)
        self.exports, self.trouble = [], None
        self.dispatcher = Dispatcher(
            self.archive,
            self.queue,
            self.client,
            ZoneInfo("UTC"),
            export_changed=self.export_changed,
            trouble_changed=self.trouble_changed,
            schedule_growth=self.schedule_growth,
        )

    def run_dispatcher(self):
        self.task = asyncio.create_task(self.dispatcher.run())

    async def stop_app(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        await self.client.close()
        self.queue.close()

    async def restart_app(self):
        await self.stop_app()
        self.start_app()
        self.run_dispatcher()

    async def export_changed(self, job, phase, reason):
        if not self.exports or self.exports[-1] != (phase, reason):
            self.exports.append((phase, reason))

    async def trouble_changed(self, message):
        self.trouble = message

    def schedule_growth(self):
        self.archive.schedule_growth(self.now.date() + timedelta(days=1), self.queue)

    def photograph(self, when, content):
        self.archive.store_frame(when, content)

    def add_export(self, photos=(b"one", b"two")):
        for index, content in enumerate(photos):
            self.photograph(self.now + timedelta(minutes=5 * index), content)
        midnight = datetime.combine(self.now.date(), time.min, UTC)
        selected = self.archive.select_range(midnight, midnight + timedelta(days=1))
        return self.queue.add(EXPORT, "x", 12, selected, {"interval": "today"}, job_id="x")

    @property
    def latest(self):
        return self.archive.custom / "Latest.mp4"

    async def idle(self):
        await until(lambda: not self.queue._select(""))

    def assert_no_temporary_files(self):
        self.assertEqual(list(self.root.rglob(".wittcam-*")), [])

    async def test_all_three_kinds_reach_their_usual_place(self):
        for hour, content in ((9, b"nine"), (12, b"noon"), (15, b"three")):
            self.photograph(self.now.replace(hour=hour), content)
        folder = self.archive.recovered / "2026-04-02"
        folder.mkdir()
        (folder / "manifest.json").write_text('{"first_index": 1, "last_index": 2}')
        for name in ("frame-001.jpg", "frame-002.jpg", "near-noon.jpg"):
            (folder / name).write_bytes(name.encode())
        start = datetime(2026, 4, 2, tzinfo=UTC)
        end = datetime(2026, 4, 3, 23, 59, 59, tzinfo=UTC)
        self.archive.maintain(self.now + timedelta(days=1), self.queue)
        self.queue.add(EXPORT, "x", 12, self.archive.select_range(start, end), job_id="x")
        self.run_dispatcher()
        await self.idle()

        self.assertEqual(
            [(fps, photos) for _, _, fps, photos in self.renderer.received],
            [
                (12, [b"frame-001.jpg", b"frame-002.jpg", b"nine", b"noon", b"three"]),
                (12, [b"nine", b"noon", b"three"]),
                (4, [b"noon"]),
            ],
        )
        self.assertEqual(self.exports, [("running", ""), ("complete", "")])
        self.assertEqual(
            self.latest.read_bytes(),
            b"video of frame-001.jpg+frame-002.jpg+nine+noon+three",
        )
        daily = self.archive.daily / "2026-04-03.mp4"
        self.assertEqual(daily.read_bytes(), b"video of nine+noon+three")
        self.assertEqual(
            (self.archive.verified / "2026-04-03.sha256").read_text(),
            self.archive._file_hash(daily),
        )
        self.assertEqual((self.archive.noon / "2026-04-03.jpg").read_bytes(), b"noon")
        growth = self.archive.growth / "Plant growth.mp4"
        self.assertEqual(growth.read_bytes(), b"video of noon")
        self.assert_no_temporary_files()
        await until(lambda: len(self.renderer.deleted) == 3)

        # Everything is up to date, so the next maintenance has nothing to queue.
        self.archive.maintain(self.now + timedelta(days=1), self.queue)
        self.assertEqual(self.queue._select(""), [])

    async def test_an_export_goes_after_the_current_video_and_before_the_rest(self):
        for day in range(3):
            self.photograph(self.now - timedelta(days=day), b"photo")
        self.archive.maintain(self.now + timedelta(days=1), self.queue)
        self.renderer.hold = True
        self.run_dispatcher()
        await until(lambda: self.renderer.job)
        self.add_export()
        self.dispatcher.wake()
        self.renderer.hold = False
        self.renderer.finish()
        await self.idle()
        jobs = [len(photos) for _, _, _, photos in self.renderer.received]
        self.assertEqual(jobs, [1, 2, 1, 1, 3])  # Day, export, days, plant growth.

    async def test_an_outage_only_delays_and_keeps_the_old_video(self):
        self.latest.write_bytes(b"old video")
        self.renderer.offline = True
        self.add_export()
        self.run_dispatcher()
        await until(lambda: self.exports)
        self.assertEqual(self.exports[0][0], "waiting")
        self.assertEqual(self.latest.read_bytes(), b"old video")
        self.assertIsNone(self.trouble)
        await asyncio.sleep(0.1)
        self.assertEqual(self.queue.export().attempt, 0)

        with patch.object(dispatcher_module, "QUIET_OUTAGE_SECONDS", 0):
            self.photograph(self.now - timedelta(days=1), b"yesterday")
            self.archive.maintain(self.now, self.queue)
            await until(lambda: self.trouble)
            self.assertIn("Videos have waited for the renderer since", self.trouble)
        self.renderer.offline = False
        await self.idle()
        await until(lambda: self.trouble is None)
        self.assertEqual([phase for phase, _ in self.exports][-2:], ["running", "complete"])
        self.assertEqual(self.latest.read_bytes(), b"video of one+two")

    async def test_a_new_export_ends_the_wait_at_once(self):
        with (
            patch.object(dispatcher_module, "FIRST_RETRY_SECONDS", 60),
            patch.object(dispatcher_module, "LONGEST_RETRY_SECONDS", 60),
        ):
            self.dispatcher._retry_seconds = 60
            self.photograph(self.now - timedelta(days=1), b"yesterday")
            self.archive.maintain(self.now, self.queue)
            self.renderer.offline = True
            self.run_dispatcher()
            await until(lambda: self.dispatcher.waiting)
            self.renderer.offline = False
            self.add_export()
            self.dispatcher.wake()
            await self.idle()
        self.assertEqual(len(self.renderer.received[0][3]), 2)

    async def test_an_app_restart_picks_up_the_running_render(self):
        self.renderer.hold = True
        self.add_export()
        self.run_dispatcher()
        await until(lambda: self.renderer.job)
        await self.restart_app()
        await until(lambda: self.exports)
        self.assertEqual(self.exports, [("running", "")])
        self.renderer.finish()
        await self.idle()
        self.assertEqual(len(self.renderer.received), 1)
        self.assertEqual(self.latest.read_bytes(), b"video of one+two")

    async def test_an_outage_during_a_render_picks_the_same_video_up(self):
        self.renderer.hold = True
        self.add_export()
        self.run_dispatcher()
        await until(lambda: ("running", "") in self.exports and self.renderer.job)
        self.renderer.offline = True
        await until(lambda: self.exports[-1][0] == "waiting")
        self.renderer.finish()
        self.renderer.offline = False
        await self.idle()
        self.assertEqual(len(self.renderer.received), 1)
        self.assertEqual(self.exports[-1], ("complete", ""))

    async def test_a_renderer_restart_sends_the_photos_again(self):
        self.renderer.hold = True
        self.add_export()
        self.run_dispatcher()
        await until(lambda: self.renderer.job)
        self.renderer.hold = False
        self.renderer.restart()
        await self.idle()
        self.assertEqual([entry[1] for entry in self.renderer.received], [1, 2])
        self.assertEqual(self.exports[-1], ("complete", ""))

    async def test_a_cut_upload_is_sent_again(self):
        self.renderer.cut_upload_after = 20
        self.add_export((b"x" * 200_000, b"y" * 200_000))
        self.run_dispatcher()
        await self.idle()
        self.assertEqual([entry[1] for entry in self.renderer.received], [2])
        self.assertEqual(self.exports[-1], ("complete", ""))

    async def test_a_crash_after_publishing_publishes_the_same_video_again(self):
        self.photograph(self.now - timedelta(days=1), b"yesterday")
        self.archive.maintain(self.now, self.queue)
        with patch.object(self.queue, "finish", side_effect=Crash):
            self.run_dispatcher()
            await asyncio.wait([self.task], timeout=5)
            self.assertIsInstance(self.task.exception(), Crash)
        self.assertEqual({job.kind for job in self.queue._select("")}, {"daily", "growth"})
        await self.restart_app()
        await self.idle()
        daily = self.archive.daily / "2026-04-02.mp4"
        self.assertEqual(daily.read_bytes(), b"video of yesterday")
        # The plant growth video used one more upload. The day itself was not rendered again.
        self.assertEqual([entry[2] for entry in self.renderer.received], [12, 4])

    async def test_wrong_results_are_never_published(self):
        for change in (
            {"frames": 1},
            {"manifest_sha256": "0" * 64},
            {"sha256": "0" * 64},
            {"size": 5},
            {"size": 10**6},
            {"size": -1},
            {"size": "17"},
            {"sha256": None},
        ):
            with self.subTest(change):
                self.latest.write_bytes(b"old video")
                self.renderer.changes = change
                self.renderer.received.clear()
                self.exports.clear()
                self.add_export()
                if self.task is None:
                    self.run_dispatcher()
                self.dispatcher.wake()
                await self.idle()
                self.assertEqual(self.exports[-1][0], "failed")
                self.assertEqual(len(self.renderer.received), 3)
                self.assertEqual(self.latest.read_bytes(), b"old video")
                self.assert_no_temporary_files()
                self.assertIsNone(self.renderer.job)

    async def test_a_result_for_another_attempt_is_not_used(self):
        self.add_export()
        self.renderer.changes = {"attempt": 7}
        self.run_dispatcher()
        await until(lambda: self.exports and self.exports[-1][0] == "waiting")
        self.assertFalse(self.latest.exists())

    async def test_an_export_that_fails_once_is_tried_again(self):
        self.renderer.failures = ["out of memory"]
        self.add_export()
        self.run_dispatcher()
        await self.idle()
        self.assertEqual(
            self.exports,
            [("running", ""), ("queued", ""), ("running", ""), ("complete", "")],
        )

    async def test_a_day_that_cannot_be_rendered_does_not_block_the_others(self):
        for day in (2, 1):
            self.photograph(self.now - timedelta(days=day), f"{day} days ago".encode())
        self.renderer.failures = ["broken photo"]
        self.archive.maintain(self.now, self.queue)
        self.run_dispatcher()
        await until(lambda: (self.archive.growth / "Plant growth.mp4").exists())
        await until(lambda: self.trouble)
        self.assertEqual(self.trouble, "Daily video 2026-04-01: broken photo")
        self.assertTrue((self.archive.daily / "2026-04-02.mp4").exists())
        job = self.queue.scheduled()[0]
        self.assertEqual((job.target, job.failures), ("2026-04-01", 1))
        self.assertGreater(job.not_before, 0)

    async def test_a_missing_photo_ends_an_export_and_reselects_a_day(self):
        self.photograph(self.now - timedelta(days=1), b"yesterday")
        self.archive.maintain(self.now, self.queue)
        self.add_export()
        self.archive.iter_day(self.now.date())[0].unlink()
        next(self.archive.originals.glob("2026-04-02/*")).unlink()
        self.run_dispatcher()
        await self.idle()
        self.assertEqual(self.exports[-1][0], "failed")
        self.assertIn("is missing", self.exports[-1][1])
        self.assertEqual(self.renderer.received, [])

    async def test_low_disk_space_keeps_the_reserve(self):
        self.add_export()
        self.run_dispatcher()
        with patch.object(archive_module, "MIN_FREE_BYTES", 10**18):
            await self.idle()
        self.assertEqual(self.exports[-1][0], "failed")
        self.assertIn("5 GiB free", self.exports[-1][1])

    async def test_cancelling_while_waiting_and_a_leftover_on_the_renderer(self):
        self.renderer.hold = True
        self.add_export()
        self.run_dispatcher()
        await until(lambda: self.renderer.job)
        self.renderer.offline = True
        await until(lambda: self.dispatcher.waiting)
        self.assertTrue(self.queue.cancel_export("x", even_if_running=True))
        self.renderer.offline = False
        self.renderer.hold = False
        # The renderer still has the cancelled export. The next video replaces it.
        self.photograph(self.now - timedelta(days=1), b"yesterday")
        self.archive.maintain(self.now, self.queue)
        self.dispatcher.wake()
        await self.idle()
        self.assertFalse(self.latest.exists())
        self.assertIn(("x", 1), self.renderer.deleted)
        self.assertTrue((self.archive.daily / "2026-04-02.mp4").exists())

    async def test_an_export_cancelled_during_its_render_is_not_published(self):
        self.renderer.hold = True
        self.add_export()
        self.run_dispatcher()
        await until(lambda: self.renderer.job)
        self.queue.finish("x")
        self.renderer.finish()
        await until(lambda: self.renderer.deleted)
        self.assertFalse(self.latest.exists())
        self.assert_no_temporary_files()

    async def test_without_a_renderer_videos_wait(self):
        self.dispatcher.client = None
        self.dispatcher.waiting = dispatcher_module.NOT_CONFIGURED
        self.add_export()
        self.run_dispatcher()
        await until(lambda: self.exports)
        self.assertEqual(self.exports, [("waiting", dispatcher_module.NOT_CONFIGURED)])
        self.assertIsNotNone(self.queue.export())

    async def test_photos_of_a_waiting_video_outlive_their_retention(self):
        expired = self.now - timedelta(days=366)
        self.photograph(expired, b"needed")
        self.photograph(expired - timedelta(days=1), b"not needed")
        recovered = self.archive.recovered / "2025-04-01"
        recovered.mkdir()
        (recovered / "frame-001.jpg").write_bytes(b"needed")
        photos = [
            self.archive.iter_day(expired.date())[0].relative_to(self.archive.work_dir).as_posix(),
            "recovered/2025-04-01/frame-001.jpg",
        ]
        self.queue.add(EXPORT, "x", 12, photos, job_id="x")
        self.archive.maintain(self.now, self.queue)
        self.assertEqual(self.archive.iter_day(expired.date() - timedelta(days=1)), [])
        self.assertTrue(all((self.archive.work_dir / photo).is_file() for photo in photos))
        self.run_dispatcher()
        await self.idle()
        self.assertEqual(self.latest.read_bytes(), b"video of needed+needed")
        self.archive.maintain(self.now + timedelta(days=1), self.queue)
        self.assertFalse(any((self.archive.work_dir / photo).exists() for photo in photos))

    async def test_new_photos_matter_more_than_a_late_video_when_space_runs_out(self):
        expired = self.now - timedelta(days=366)
        self.photograph(expired, b"needed")
        frame = self.archive.iter_day(expired.date())[0]
        photo = frame.relative_to(self.archive.work_dir).as_posix()
        self.queue.add(EXPORT, "x", 12, [photo], job_id="x")
        with patch.object(archive_module, "MIN_FREE_BYTES", 10**18):
            self.archive.maintain(self.now, self.queue)
        self.assertFalse(frame.exists())

    async def test_the_manifest_names_no_files(self):
        self.add_export()
        self.run_dispatcher()
        with patch.object(self.client, "send", wraps=self.client.send) as send:
            await self.idle()
        manifest = json.loads(send.call_args.args[2])
        self.assertEqual(manifest["sizes"], [3, 3])
        self.assertEqual(
            manifest.keys(), {"version", "fps", "sizes", "max_output_bytes"}
        )


if __name__ == "__main__":
    unittest.main()

"""The WittCam app and this renderer, joined over TLS, with real photos and real FFmpeg."""

import asyncio
from datetime import UTC, datetime, time, timedelta
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp import web
from PIL import Image

import renderer

APP = Path(__file__).resolve().parents[2] / "wittcam/rootfs/opt/wittcam"


# The image build has only the renderer's own files. The repository's workflow runs this test.
@unittest.skipUnless(APP.is_dir(), "the WittCam app is not beside the renderer")
class WithAppTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(sys, "path", [str(APP), *sys.path]))
        import archive
        import dispatcher
        import jobs
        import render_client

        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.enterContext(patch.object(archive, "MIN_FREE_BYTES", 0))
        self.enterContext(patch.object(dispatcher, "POLL_SECONDS", 0.05))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        self.archive = archive.Archive(self.root / "work", self.root / "media")
        self.queue = jobs.JobQueue(self.archive.work_dir / "queue.sqlite3")
        self.addCleanup(self.queue.close)
        certificate, key = self.root / "tls.crt", self.root / "tls.key"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:prime256v1", "-noenc", "-days", "30", "-subj", "/CN=renderer",
             "-addext", "extendedKeyUsage=serverAuth", "-addext", "subjectAltName=DNS:localhost",
             "-keyout", key, "-out", certificate], check=True, capture_output=True)
        own = render_client.client_certificate(self.archive.work_dir)
        (self.root / "client.crt").write_text(render_client.public_certificate(own))

        self.settings = renderer.Settings(self.root / "scratch", threads=2)
        self.context = renderer.tls_context(certificate, key, self.root / "client.crt")
        self.port = None
        self.runner = None
        await self.start_renderer()
        self.addAsyncCleanup(self.stop_renderer)
        client = render_client.RenderClient(
            f"https://localhost:{self.port}",
            render_client.tls_context(own, certificate.read_text()))
        self.addAsyncCleanup(client.close)

        self.phases = []
        self.trouble = []

        async def export_changed(job, phase, reason):
            self.phases.append((phase, reason))

        async def trouble_changed(message):
            self.trouble.append(message)

        self.day = datetime(2026, 4, 3, tzinfo=UTC)
        self.dispatcher = dispatcher.Dispatcher(
            self.archive, self.queue, client, ZoneInfo("UTC"),
            export_changed=export_changed, trouble_changed=trouble_changed,
            schedule_growth=lambda: self.archive.schedule_growth(
                self.day.date() + timedelta(days=1), self.queue))

    async def start_renderer(self):
        self.app = renderer.create_app(self.settings)
        self.runner = web.AppRunner(self.app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", self.port or 0, ssl_context=self.context)
        await site.start()
        self.port = self.runner.addresses[0][1]

    async def stop_renderer(self):
        await self.runner.cleanup()

    def photo(self, shade, size=(160, 120)):
        output = BytesIO()
        Image.new("RGB", size, (shade, shade, shade)).save(output, "JPEG")
        return output.getvalue()

    async def run_until_idle(self):
        task = asyncio.create_task(self.dispatcher.run())
        try:
            async with asyncio.timeout(60):
                while self.queue._select(""):
                    await asyncio.sleep(0.05)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def shades(self, path):
        """Decode a published video to one grey value per frame."""
        stream = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", path]))["streams"][0]
        self.assertEqual((stream["codec_name"], stream["width"], stream["height"]),
                         ("h264", 1600, 1200))
        data = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", path, "-vf", "crop=2:2,scale=1:1,format=gray",
             "-f", "rawvideo", "-"])
        return stream["r_frame_rate"], [round(value / 20) * 20 for value in data]

    async def test_every_kind_of_video_end_to_end(self):
        # One day recovered from an old video, then one with original photos in two sizes.
        recovered = self.archive.recovered / "2026-04-02"
        recovered.mkdir()
        (recovered / "manifest.json").write_text('{"first_index": 3, "last_index": 4}')
        for name, shade in (("frame-003", 40), ("frame-004", 60), ("near-noon", 80)):
            (recovered / f"{name}.jpg").write_bytes(self.photo(shade))
        for hour, shade, size in ((9, 100, (160, 120)), (12, 140, (320, 240)), (15, 180, (160, 120))):
            self.archive.store_frame(self.day.replace(hour=hour), self.photo(shade, size))
        self.archive.maintain(self.day + timedelta(days=1), self.queue)
        start = self.day - timedelta(days=1)
        end = datetime.combine(self.day, time.max, UTC)
        self.queue.add("export", "x", 12, self.archive.select_range(start, end), job_id="0" * 32)
        await self.run_until_idle()

        self.assertEqual(self.phases, [("running", ""), ("complete", "")])
        self.assertEqual(set(self.trouble), {None})
        custom = self.archive.custom / "Latest.mp4"
        self.assertEqual(self.shades(custom), ("12/1", [40, 60, 100, 140, 180]))
        daily = self.archive.daily / "2026-04-03.mp4"
        self.assertEqual(self.shades(daily), ("12/1", [100, 140, 180]))
        growth = self.archive.growth / "Plant growth.mp4"
        self.assertEqual(self.shades(growth), ("4/1", [140]))

        photos = self.archive.select_range(start, end, daily=True)
        self.queue.add("export", "y", 4, photos, job_id="1" * 32)
        await self.run_until_idle()
        self.assertEqual(self.shades(custom), ("4/1", [80, 140]))
        self.assertEqual(list(self.settings.scratch.iterdir()), [])

    async def test_a_renderer_restart_during_a_render(self):
        folder = self.root / "bin"
        folder.mkdir()
        (folder / "ffmpeg").write_text("#!/bin/sh\nexec sleep 60\n")
        (folder / "ffmpeg").chmod(0o755)
        self.archive.store_frame(self.day.replace(hour=12), self.photo(100))
        self.archive.maintain(self.day + timedelta(days=1), self.queue)
        with patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}"):
            task = asyncio.create_task(self.dispatcher.run())
            async with asyncio.timeout(10):
                while (job := self.app[renderer._RENDERER].current) is None or not job.task:
                    await asyncio.sleep(0.02)
            await self.stop_renderer()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.start_renderer()
        await self.run_until_idle()
        self.assertEqual(self.shades(self.archive.daily / "2026-04-03.mp4"), ("12/1", [100]))

    async def test_a_broken_photo_is_reported_and_leaves_no_video(self):
        self.archive.store_frame(self.day.replace(hour=12), b"\xff\xd8broken\xff\xd9")
        self.archive.maintain(self.day + timedelta(days=1), self.queue)
        task = asyncio.create_task(self.dispatcher.run())
        async with asyncio.timeout(20):
            while not any(self.trouble):
                await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertIn("Daily video 2026-04-03", self.trouble[-1])
        self.assertEqual(list(self.archive.daily.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

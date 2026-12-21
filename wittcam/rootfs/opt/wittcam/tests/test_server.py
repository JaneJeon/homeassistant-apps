"""Exercise the app API against independent HTTP connections to an HP10 mock."""

import asyncio
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from astral import Observer
from PIL import Image

from archive import ArchiveError
from recorder import ArchiveUnavailable
from server import Options, _RECORDER, _export_range, create_app


class MockCamera:
    def __init__(self):
        self.requests = []
        self.active_requests = 0
        self.peak_requests = 0
        self.invalid_frames = 0
        self.lost_acknowledgement = False
        self.settings = {"brightness": "0", "contrast": "0", "resolution": "13"}
        output = BytesIO()
        Image.new("RGB", (16, 12), "green").save(output, format="JPEG")
        self.jpeg = output.getvalue()
        self.app = web.Application()
        self.app.add_routes([web.route("*", "/{path}", self.handle)])

    async def handle(self, request):
        self.requests.append(request.path)
        self.active_requests += 1
        self.peak_requests = max(self.peak_requests, self.active_requests)
        try:
            await asyncio.sleep(0.015)
            if request.path == "/capture":
                if self.invalid_frames:
                    self.invalid_frames -= 1
                    corrupt = b"\xff\xd8corrupt\xff\xd9"
                    return web.Response(body=corrupt, content_type="image/jpeg")
                return web.Response(body=self.jpeg, content_type="image/jpeg")
            if request.path == "/get_video_info":
                return web.json_response(self.settings)
            if request.path == "/get_ws_settings":
                return web.json_response({"sta_mac": "AA-BB-CC-DD-EE-FF"})
            if request.path == "/set_video_info":
                self.settings.update(await request.json())
                if self.lost_acknowledgement:
                    request.transport.close()
                return web.Response()
            raise web.HTTPNotFound()
        finally:
            self.active_requests -= 1


class AppTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.work = root / "data"
        self.media = root / "media"
        self.camera = MockCamera()
        self.camera_server = TestServer(self.camera.app)
        await self.camera_server.start_server()
        self.addAsyncCleanup(self.camera_server.close)
        self.zone = ZoneInfo("America/Los_Angeles")
        self.options = Options(
            "synthetic-test-secret",
            True,
            f"{self.camera_server.host}:{self.camera_server.port}",
            Observer(37.5, -122, 0),
            self.zone,
        )
        self.authorized = {"Authorization": "Bearer synthetic-test-secret"}
        self.prepare = self.enterContext(patch("server.prepare"))
        self.daylight = self.enterContext(
            patch("recorder.daylight", side_effect=self.no_daylight)
        )
        self.enterContext(patch("archive.MIN_FREE_BYTES", 0))

    @staticmethod
    def no_daylight(observer, day, zone):
        midnight = datetime.combine(day, datetime.min.time(), zone)
        return midnight + timedelta(days=1), midnight + timedelta(days=1)

    async def start_app(self, options):
        app = create_app(options, work_dir=self.work, media_dir=self.media)
        server = TestServer(app)
        client = TestClient(server)
        self.addAsyncCleanup(client.close)
        await client.start_server()
        self.app_client = client
        return app

    async def status(self):
        async with self.app_client.get(
            "/v1/status", headers=self.authorized
        ) as response:
            self.assertEqual(response.status, 200)
            return await response.json()

    async def test_standby_only_exposes_authenticated_status_and_health(self):
        await self.start_app(Options(self.options.api_token))
        async with self.app_client.get("/health") as response:
            self.assertEqual(await response.json(), {"status": "ok"})
        for path in (
            "/v1/status",
            "/v1/camera",
            "/v1/settings",
            "/v1/snapshot",
            "/v1/exports",
            "/v1/days",
            "/v1/calendar-exports",
        ):
            async with self.app_client.get(path) as response:
                self.assertEqual(response.status, 401)
                self.assertNotIn(self.options.api_token, await response.text())
        for method, path in (
            ("GET", "/v1/camera"),
            ("GET", "/v1/settings"),
            ("PUT", "/v1/settings"),
            ("GET", "/v1/snapshot"),
            ("POST", "/v1/exports"),
            ("GET", "/v1/days"),
            ("POST", "/v1/calendar-exports"),
        ):
            async with self.app_client.request(
                method, path, headers=self.authorized
            ) as response:
                self.assertEqual(response.status, 503)
        self.assertEqual((await self.status())["export"]["state"], "idle")
        self.assertEqual(self.camera.requests, [])
        self.assertFalse(self.work.exists())
        self.assertFalse(self.media.exists())
        self.prepare.assert_not_called()
        self.daylight.assert_not_called()

    async def test_failed_import_prevents_any_camera_access(self):
        self.prepare.side_effect = OSError("missing verified import")
        with self.assertRaisesRegex(OSError, "missing verified import"):
            await self.start_app(self.options)
        self.prepare.assert_called_once_with(self.work)
        self.assertEqual(self.camera.requests, [])
        self.assertFalse(self.media.exists())

    async def test_calendar_days_and_exports(self):
        app = await self.start_app(self.options)
        recorder = app[_RECORDER]
        await recorder.maintenance_task
        archive = await recorder._get_archive()
        today = datetime.now(self.zone).date()
        first, last = today - timedelta(days=2), today
        self.daylight.side_effect = lambda observer, day, zone: (
            datetime.combine(day, datetime.min.time(), zone) + timedelta(hours=6),
            datetime.combine(day, datetime.min.time(), zone) + timedelta(hours=18),
        )

        def frame(day, hour):
            archive.store_frame(
                datetime.combine(day, datetime.min.time(), self.zone)
                + timedelta(hours=hour),
                b"jpeg",
            )

        frame(first, 12)
        frame(first, 13)
        frame(last, 12)
        frame(today - timedelta(days=1), 1)
        frame(today - timedelta(days=366), 12)
        frame(today + timedelta(days=1), 12)
        async with self.app_client.get("/v1/days", headers=self.authorized) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(
                await response.json(),
                {
                    "timezone": self.zone.key,
                    "days": {first.isoformat(): 2, last.isoformat(): 1},
                },
            )

        for data in (
            {},
            {"start_date": first.isoformat()},
            {"start_date": last.isoformat(), "end_date": first.isoformat()},
            {"start_date": first.isoformat(), "end_date": last.isoformat(), "daily": 1},
            {
                "start_date": first.isoformat(),
                "end_date": last.isoformat(),
                "start_time": "12:00",
            },
            {
                "start_date": first.isoformat(),
                "end_date": (today - timedelta(days=1)).isoformat(),
            },
        ):
            async with self.app_client.post(
                "/v1/calendar-exports", headers=self.authorized, json=data
            ) as response:
                self.assertEqual(response.status, 400, data)
        self.assertIsNone(recorder.export_task)
        data = {
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
            "daily": True,
        }
        started, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def render(start, end, *, daily):
            loop.call_soon_threadsafe(started.set)
            release.wait(5)
            return 2

        with patch.object(archive, "render_range", side_effect=render):
            try:
                async with self.app_client.post(
                    "/v1/calendar-exports", headers=self.authorized, json=data
                ) as response:
                    self.assertEqual(response.status, 202)
                await asyncio.wait_for(started.wait(), 2)
                async with self.app_client.post(
                    "/v1/calendar-exports", headers=self.authorized, json=data
                ) as response:
                    self.assertEqual(response.status, 409)
            finally:
                release.set()
            await recorder.export_task
            data["end_date"] = data["start_date"]
            async with self.app_client.post(
                "/v1/calendar-exports", headers=self.authorized, json=data
            ) as response:
                self.assertEqual(response.status, 202)
            await recorder.export_task
        for path in (archive.originals / first.isoformat()).iterdir():
            path.unlink()
        async with self.app_client.post(
            "/v1/calendar-exports", headers=self.authorized, json=data
        ) as response:
            self.assertEqual(response.status, 400)

    async def test_calendar_lists_recovered_dates_and_accepts_them_as_endpoints(self):
        app = await self.start_app(self.options)
        recorder = app[_RECORDER]
        await recorder.maintenance_task
        archive = await recorder._get_archive()
        day = (datetime.now(self.zone).date() - timedelta(days=2)).isoformat()
        folder = archive.recovered / day
        folder.mkdir()
        (folder / "manifest.json").write_text('{"first_index":1,"last_index":2}')
        for name in ("frame-001.jpg", "frame-002.jpg", "near-noon.jpg"):
            (folder / name).write_bytes(self.camera.jpeg)
        async with self.app_client.get("/v1/days", headers=self.authorized) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(
                await response.json(),
                {"timezone": self.zone.key, "days": {day: 2}, "recovered_days": [day]},
            )
        with patch.object(archive, "_encode") as encode:
            async with self.app_client.post(
                "/v1/calendar-exports",
                headers=self.authorized,
                json={"start_date": day, "end_date": day, "daily": True},
            ) as response:
                self.assertEqual(response.status, 202)
            await recorder.export_task
            self.assertEqual(encode.call_args.args[0], [folder / "near-noon.jpg"])
        self.assertEqual((await self.status())["export"]["state"], "complete")

    async def test_calendar_unavailable_archive(self):
        app = await self.start_app(self.options)
        recorder = app[_RECORDER]
        await recorder.maintenance_task
        with patch.object(
            recorder, "_get_archive", side_effect=ArchiveUnavailable("unavailable")
        ):
            async with self.app_client.get(
                "/v1/days", headers=self.authorized
            ) as response:
                self.assertEqual(response.status, 503)
            today = datetime.now(self.zone).date().isoformat()
            async with self.app_client.post(
                "/v1/calendar-exports",
                headers=self.authorized,
                json={"start_date": today, "end_date": today},
            ) as response:
                self.assertEqual(response.status, 503)

    async def test_default_options_start_standby_with_private_routes_locked(self):
        options_file = self.work.parent / "options.json"
        options_file.write_text('{"active": false, "api_token": ""}')
        await self.start_app(Options.read(options_file))
        async with self.app_client.get("/health") as response:
            self.assertEqual(response.status, 200)
        async with self.app_client.get(
            "/v1/status", headers={"Authorization": "Bearer "}
        ) as response:
            self.assertEqual(response.status, 401)
        self.prepare.assert_not_called()

        options_file.write_text('{"active": true, "api_token": ""}')
        with self.assertRaisesRegex(ValueError, "Set an api_token"):
            Options.read(options_file)

    async def test_all_camera_routes_share_one_connection_slot(self):
        await self.start_app(self.options)
        self.camera.lost_acknowledgement = True
        requests = [
            self.app_client.put(
                "/v1/settings",
                headers=self.authorized,
                json={"field": "brightness", "value": 2},
            ),
            self.app_client.get("/v1/camera", headers=self.authorized),
            self.app_client.get("/v1/settings", headers=self.authorized),
            *(
                self.app_client.get("/v1/snapshot", headers=self.authorized)
                for _ in range(8)
            ),
        ]
        write, mac, settings, *snapshots = await asyncio.gather(*requests)
        self.assertEqual(write.status, 200)
        self.assertEqual((await write.json())["brightness"], 2)
        self.assertEqual(await mac.json(), {"mac": "aa:bb:cc:dd:ee:ff"})
        self.assertEqual(settings.status, 200)
        for snapshot in snapshots:
            self.assertEqual(snapshot.status, 200)
            self.assertEqual(await snapshot.read(), self.camera.jpeg)
        self.assertEqual(self.camera.peak_requests, 1)
        self.assertEqual(self.camera.requests.count("/capture"), 1)
        write_index = self.camera.requests.index("/set_video_info")
        self.assertEqual(self.camera.requests[write_index + 1], "/get_video_info")
        async with self.app_client.get(
            "/v1/snapshot", headers=self.authorized
        ) as response:
            self.assertEqual(await response.read(), self.camera.jpeg)
        self.assertEqual(self.camera.requests.count("/capture"), 1)

    async def test_bad_payloads_and_unreadable_jpeg(self):
        await self.start_app(self.options)
        for body in (
            {"field": "resolution", "value": 11},
            {"field": "h_mirror", "value": True},
            {"field": [], "value": 1},
            {"field": "brightness", "value": 1, "extra": 2},
        ):
            async with self.app_client.put(
                "/v1/settings", headers=self.authorized, json=body
            ) as response:
                self.assertEqual(response.status, 400)
                self.assertIn("error", await response.json())
        for body in (
            [],
            {"start_date": "2026-1-1"},
            {"start_date": "2026-12-16", "daily": "true"},
        ):
            async with self.app_client.post(
                "/v1/exports", headers=self.authorized, json=body
            ) as response:
                self.assertEqual(response.status, 400)
        self.assertEqual(self.camera.requests, [])
        self.camera.invalid_frames = 1
        async with self.app_client.get(
            "/v1/snapshot", headers=self.authorized
        ) as response:
            self.assertEqual(response.status, 502)
            self.assertEqual(
                (await response.json())["error"], "Camera returned an unreadable JPEG"
            )
        self.assertEqual(self.camera.requests, ["/capture"])

    async def test_scheduled_capture_retries_while_export_runs_and_status_survives_restart(
        self,
    ):
        app = await self.start_app(self.options)
        recorder = app[_RECORDER]
        await recorder.capture_task
        await recorder.maintenance_task
        archive = await recorder._get_archive()
        render_started = asyncio.Event()
        allow_render = Event()
        loop = asyncio.get_running_loop()

        def render_range(start, end, *, daily):
            loop.call_soon_threadsafe(render_started.set)
            if not allow_render.wait(5):
                raise RuntimeError("Test export did not resume")
            return 1

        data = {"start_date": datetime.now(self.zone).date().isoformat()}
        with patch.object(archive, "render_range", side_effect=render_range):
            try:
                async with self.app_client.post(
                    "/v1/exports", headers=self.authorized, json=data
                ) as response:
                    self.assertEqual(response.status, 202)
                    job_id = (await response.json())["id"]
                await asyncio.wait_for(render_started.wait(), 2)
                async with self.app_client.post(
                    "/v1/exports", headers=self.authorized, json=data
                ) as response:
                    self.assertEqual(response.status, 409)
                now = datetime.now(self.zone).replace(
                    hour=12, minute=0, second=0, microsecond=0
                )
                self.daylight.side_effect = None
                self.daylight.return_value = now.replace(hour=5), now.replace(hour=21)
                self.camera.invalid_frames = 1
                await asyncio.wait_for(recorder._capture(now, False), 2)
                status = await self.status()
                self.assertEqual(status["last_capture"], now.isoformat())
                self.assertIsNone(status["capture_error"])
                self.assertEqual(status["export"]["state"], "running")
                self.assertEqual(self.camera.requests, ["/capture", "/capture"])
                self.assertEqual(
                    list(archive.originals.glob("*/*.jpg"))[0].read_bytes(),
                    self.camera.jpeg,
                )
            finally:
                allow_render.set()
            await recorder.export_task
        status = await self.status()
        self.assertEqual(status["export"]["id"], job_id)
        self.assertEqual(status["export"]["state"], "complete")
        self.assertEqual(status["export"]["count"], 1)
        await self.app_client.close()
        await self.start_app(Options(self.options.api_token))
        self.assertEqual(await self.status(), status)

    async def test_shutdown_stops_the_encoder_and_persists_failed_export(self):
        app = await self.start_app(self.options)
        recorder = app[_RECORDER]
        archive = await recorder._get_archive()
        render_started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def render_range(start, end, *, daily):
            loop.call_soon_threadsafe(render_started.set)
            if not archive._encoding_stopped.wait(5):
                raise RuntimeError("Test export did not stop")
            raise ArchiveError("encoding stopped")

        data = {"start_date": datetime.now(self.zone).date().isoformat()}
        with patch.object(archive, "render_range", side_effect=render_range):
            async with self.app_client.post(
                "/v1/exports", headers=self.authorized, json=data
            ) as response:
                self.assertEqual(response.status, 202)
                job_id = (await response.json())["id"]
            await asyncio.wait_for(render_started.wait(), 2)
            await asyncio.wait_for(self.app_client.close(), 2)

        await self.start_app(Options(self.options.api_token))
        export = (await self.status())["export"]
        self.assertEqual(export["id"], job_id)
        self.assertEqual(export["state"], "failed")
        self.assertIn("app is stopping", export["message"])


class ExportRangeTest(unittest.TestCase):
    def test_repeated_hour_includes_both_occurrences(self):
        zone = ZoneInfo("America/Los_Angeles")
        start, end, daily = _export_range(
            {
                "start_date": "2026-11-01",
                "start_time": "01:30:00",
                "end_time": "01:30:00",
            },
            zone,
            date(2026, 11, 1),
        )
        self.assertEqual(end.timestamp() - start.timestamp(), 3600)
        self.assertFalse(daily)

    def test_skipped_hour_fails_validation(self):
        with self.assertRaisesRegex(ValueError, "did not occur"):
            _export_range(
                {"start_date": "2026-03-08", "start_time": "02:30:00"},
                ZoneInfo("America/Los_Angeles"),
                date(2026, 3, 8),
            )


if __name__ == "__main__":
    unittest.main()

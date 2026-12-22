"""Exercise the app API against independent HTTP connections to an HP10 mock."""

import asyncio
from datetime import date, datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from astral import Observer
from PIL import Image

from fake_renderer import FakeRenderer, until
from recorder import ArchiveUnavailable
from render_client import RenderClient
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
        for name in ("POLL_SECONDS", "FIRST_RETRY_SECONDS", "LONGEST_RETRY_SECONDS"):
            self.enterContext(patch(f"dispatcher.{name}", 0.01))
        self.renderer = FakeRenderer()
        renderer_server = TestServer(self.renderer.app)
        await renderer_server.start_server()
        self.addAsyncCleanup(renderer_server.close)
        # Certificates have their own tests. Here the renderer speaks plain HTTP.
        self.enterContext(
            patch(
                "server._render_client",
                side_effect=lambda options, work_dir: RenderClient(
                    str(renderer_server.make_url("")), None
                ),
            )
        )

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

    async def export(self, data, expected=202, path="/v1/exports"):
        async with self.app_client.post(
            path, headers=self.authorized, json=data
        ) as response:
            self.assertEqual(response.status, expected, await response.text())
            return (await response.json()).get("id")

    async def cancel(self, job_id):
        async with self.app_client.delete(
            f"/v1/exports/{job_id}", headers=self.authorized
        ) as response:
            return response.status

    async def phase(self, expected):
        async with asyncio.timeout(5):
            while (status := await self.status())["export_phase"] != expected:
                await asyncio.sleep(0.01)
        return status

    async def app_with_photos(self):
        """Start the app with two photos taken today and return their archive."""
        app = await self.start_app(self.options)
        recorder = app[_RECORDER]
        await recorder.maintenance_task
        archive = await recorder._get_archive()
        self.daylight.side_effect = lambda observer, day, zone: (
            datetime.combine(day, datetime.min.time(), zone),
            datetime.combine(day, datetime.min.time(), zone) + timedelta(days=1),
        )
        noon = datetime.now(self.zone).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        for minutes in (0, 5):
            archive.store_frame(noon + timedelta(minutes=minutes), b"photo")
        self.today = {"start_date": noon.date().isoformat()}
        return recorder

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
            ("DELETE", "/v1/exports/1"),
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
        self.assertEqual((await self.status())["export_phase"], "idle")
        data = {
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
            "daily": True,
        }
        calendar = "/v1/calendar-exports"
        self.renderer.hold = True
        await self.export(data, path=calendar)
        await until(lambda: self.renderer.job)
        await self.export(data, 409, calendar)
        self.renderer.hold = False
        self.renderer.finish()
        export = (await self.phase("complete"))["export"]
        self.assertEqual((export["state"], export["count"]), ("complete", 2))
        self.assertIn("Exported 2 photos to Custom", export["message"])
        self.assertIn("Skipped 1 date with no", export["message"])
        data["end_date"] = data["start_date"]
        await self.export(data, path=calendar)
        await until(lambda: len(self.renderer.received) == 2)
        self.assertEqual((await self.phase("complete"))["export"]["count"], 1)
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
        await self.export(
            {"start_date": day, "end_date": day, "daily": True},
            path="/v1/calendar-exports",
        )
        await self.phase("complete")
        self.assertEqual(self.renderer.received[0][2:], (4, [self.camera.jpeg]))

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

    async def test_scheduled_capture_retries_while_export_runs(self):
        recorder = await self.app_with_photos()
        await recorder.capture_task
        self.renderer.hold = True
        job_id = await self.export(self.today)
        await self.phase("running")
        now = datetime.now(self.zone).replace(
            hour=13, minute=0, second=0, microsecond=0
        )
        self.camera.requests.clear()
        self.camera.invalid_frames = 1
        await asyncio.wait_for(recorder._capture(now, False), 2)
        status = await self.status()
        self.assertEqual(status["last_capture"], now.isoformat())
        self.assertIsNone(status["capture_error"])
        self.assertEqual(status["export"]["state"], "running")
        self.assertEqual(self.camera.requests, ["/capture", "/capture"])
        await until(lambda: self.renderer.job)
        self.renderer.finish()
        status = await self.phase("complete")
        self.assertEqual(status["export"]["id"], job_id)
        # The photo taken during the render belongs to the next export.
        self.assertEqual(status["export"]["count"], 2)
        await self.app_client.close()
        await self.start_app(Options(self.options.api_token))
        self.assertEqual(await self.status(), status)

    async def test_an_export_survives_an_app_restart(self):
        await self.app_with_photos()
        self.renderer.hold = True
        job_id = await self.export(self.today)
        await until(lambda: self.renderer.job)
        await asyncio.wait_for(self.app_client.close(), 2)
        self.renderer.finish()
        await self.start_app(self.options)
        export = (await self.phase("complete"))["export"]
        self.assertEqual((export["id"], export["count"]), (job_id, 2))
        self.assertEqual(len(self.renderer.received), 1)
        self.assertTrue((self.media / "Custom" / "Latest.mp4").exists())

    async def test_waiting_cancelling_and_choosing_other_dates(self):
        await self.app_with_photos()
        await self.export(self.today)
        first = await self.phase("complete")
        self.assertEqual(first["latest_export"]["id"], first["export"]["id"])

        self.renderer.offline = True
        job_id = await self.export(self.today)
        status = await self.phase("waiting")
        # An older integration sees a state that it knows.
        self.assertEqual(status["export"]["state"], "queued")
        self.assertEqual(
            status["export"].keys(), {"id", "state", "message", "count"}
        )
        self.assertIn("Waiting for the renderer", status["export"]["message"])
        self.assertEqual(status["latest_export"], first["latest_export"])
        await self.export(self.today, 409)
        self.assertEqual(await self.cancel("another"), 409)
        self.assertEqual(await self.cancel(job_id), 204)
        status = await self.status()
        self.assertEqual(status["export_phase"], "cancelled")
        self.assertEqual(status["export"]["state"], "idle")
        self.assertEqual(await self.cancel(job_id), 409)

        second = await self.export(self.today)
        await self.phase("waiting")
        self.renderer.offline = False
        status = await self.phase("complete")
        self.assertEqual(status["latest_export"]["id"], second)
        self.assertEqual(await self.cancel(second), 409)

    async def test_an_export_without_a_renderer_waits_and_says_why(self):
        with patch("server._render_client", return_value=None):
            await self.app_with_photos()
        await self.export(self.today)
        message = (await self.phase("waiting"))["export"]["message"]
        self.assertIn("No renderer is set up", message)
        # Setting one up later is enough.
        await self.app_client.close()
        await self.start_app(self.options)
        await self.phase("complete")

    async def test_a_rendering_export_cannot_be_cancelled(self):
        await self.app_with_photos()
        self.renderer.hold = True
        job_id = await self.export(self.today)
        await until(lambda: self.renderer.job)
        self.assertEqual(await self.cancel(job_id), 409)
        self.renderer.finish()
        await self.phase("complete")

    async def test_an_export_without_photos_fails_and_the_next_one_works(self):
        await self.app_with_photos()
        yesterday = datetime.now(self.zone).date() - timedelta(days=1)
        await self.export({"start_date": yesterday.isoformat()})
        export = (await self.status())["export"]
        self.assertEqual(export["state"], "failed")
        self.assertIn("no daylight originals", export["message"])
        await self.export(self.today)
        await self.phase("complete")

    async def test_updating_from_1_2_0(self):
        done = {"id": "old", "state": "complete", "message": "Exported 9", "count": 9}
        self.work.mkdir()
        for state in ("complete", "running"):
            with self.subTest(state):
                (self.work / "status.json").write_text(
                    json.dumps(
                        {
                            "last_capture": None,
                            "capture_error": None,
                            "archive_error": None,
                            "export": {**done, "state": state},
                        }
                    )
                )
                app = await self.start_app(self.options)
                await app[_RECORDER].maintenance_task
                status = await self.status()
                if state == "complete":
                    self.assertEqual(status["export"], done)
                    self.assertEqual(
                        status["latest_export"],
                        {"id": "old", "message": "Exported 9", "count": 9},
                    )
                else:
                    self.assertEqual(status["export_phase"], "failed")
                    self.assertIn("restarted", status["export"]["message"])
                    self.assertIsNone(status["latest_export"])
                await self.app_client.close()

    async def test_scheduled_videos_and_their_errors(self):
        recorder = await self.app_with_photos()
        archive = await recorder._get_archive()
        now = datetime.now(self.zone)
        archive.store_frame(
            now.replace(hour=12, minute=0) - timedelta(days=1), b"yesterday"
        )
        self.renderer.failures = ["broken photo"]
        await recorder._maintain(now, None)
        async with asyncio.timeout(5):
            while (await self.status())["archive_error"] is None:
                await asyncio.sleep(0.01)
        yesterday = (now - timedelta(days=1)).date()
        self.assertEqual(
            (await self.status())["archive_error"],
            f"Daily video {yesterday}: broken photo",
        )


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

import asyncio
from dataclasses import replace
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import ClientError, ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import renderer
import video

JOB = "a" * 32
OTHER = "b" * 32


def photo(red: int, size=(160, 120)) -> bytes:
    output = BytesIO()
    Image.new("RGB", size, (red, 0, 0)).save(output, "JPEG")
    return output.getvalue()


def manifest(photos: list[bytes], **changes) -> bytes:
    return json.dumps({"version": 1, "fps": 12, "sizes": [len(data) for data in photos],
                       "max_output_bytes": 10**8, **changes}).encode()


def body(photos: list[bytes], raw: bytes | None = None, **changes) -> bytes:
    raw = manifest(photos, **changes) if raw is None else raw
    return len(raw).to_bytes(4) + raw + b"".join(photos)


class RendererTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.scratch = self.root / "scratch"
        self.settings = renderer.Settings(self.scratch, threads=2)
        self.photos = [photo(red) for red in (40, 120, 200)]

    async def serve(self, **changes) -> TestClient:
        client = TestClient(TestServer(renderer.create_app(replace(self.settings, **changes))))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def finished(self, client: TestClient, job=JOB, attempt=1) -> dict:
        async with asyncio.timeout(30):
            while True:
                status = await (await client.get(f"/v1/jobs/{job}/{attempt}")).json()
                if status["state"] in ("complete", "failed"):
                    return status
                await asyncio.sleep(0.02)

    def fake_ffmpeg(self, script: str):
        """Put a stand-in for FFmpeg first on PATH."""
        folder = self.root / "bin"
        folder.mkdir()
        (folder / "ffmpeg").write_text("#!/bin/sh\n" + script)
        (folder / "ffmpeg").chmod(0o755)
        return patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}")

    def assert_scratch_is_empty(self):
        self.assertEqual(list(self.scratch.iterdir()), [])

    async def test_renders_every_photo_in_order_and_returns_the_verified_video(self):
        client = await self.serve()
        # The archive mixes camera resolutions and recovered frames in one export.
        photos = [photo(40), photo(80, (320, 240)), photo(120, (160, 90)), photo(160), photo(200)]
        response = await client.put(f"/v1/jobs/{JOB}/1", data=body(photos, fps=4))
        self.assertEqual(response.status, 202)
        status = await self.finished(client)
        self.assertEqual((status["state"], status["frames"]), ("complete", 5))
        self.assertEqual(status["manifest_sha256"],
                         hashlib.sha256(manifest(photos, fps=4)).hexdigest())

        response = await client.get(f"/v1/jobs/{JOB}/1/result")
        data = await response.read()
        self.assertEqual(response.content_type, "video/mp4")
        self.assertEqual((len(data), hashlib.sha256(data).hexdigest()),
                         (status["size"], status["sha256"]))
        result = self.root / "result.mp4"
        result.write_bytes(data)
        probe = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", result]))["streams"]
        self.assertEqual([(stream["codec_name"], stream["width"], stream["height"],
                           stream["pix_fmt"], stream["r_frame_rate"]) for stream in probe],
                         [("h264", 1600, 1200, "yuv420p", "4/1")])
        middles = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", result, "-vf", "crop=2:2,scale=1:1,format=rgb24",
             "-f", "rawvideo", "-"])
        reds = list(middles[::3])
        self.assertEqual(len(reds), 5)
        for actual, expected in zip(reds, (40, 80, 120, 160, 200)):
            self.assertAlmostEqual(actual, expected, delta=12)

        self.assertEqual((await client.delete(f"/v1/jobs/{JOB}/1")).status, 204)
        self.assertEqual((await client.get(f"/v1/jobs/{JOB}/1")).status, 404)
        self.assert_scratch_is_empty()

    async def test_repeating_a_job_does_not_render_it_again(self):
        client = await self.serve()
        await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
        first = await self.finished(client)
        response = await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
        self.assertEqual((response.status, await response.json()), (200, first))
        for _ in range(2):
            self.assertEqual((await client.delete(f"/v1/jobs/{JOB}/1")).status, 204)

    async def test_one_job_at_a_time_and_the_refusal_names_the_active_job(self):
        client = await self.serve()
        await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
        for job, attempt in ((OTHER, 1), (JOB, 2)):
            response = await client.put(f"/v1/jobs/{job}/{attempt}", data=body(self.photos))
            self.assertEqual(response.status, 409)
            active = (await response.json())["active"]
            self.assertEqual((active["job"], active["attempt"]), (JOB, 1))
            # Deleting a job that is not there must not touch the active one.
            await client.delete(f"/v1/jobs/{job}/{attempt}")
        self.assertEqual((await self.finished(client))["state"], "complete")
        await client.delete(f"/v1/jobs/{JOB}/1")
        response = await client.put(f"/v1/jobs/{JOB}/2", data=body(self.photos))
        self.assertEqual(response.status, 202)
        self.assertEqual((await self.finished(client, attempt=2))["state"], "complete")

    async def test_malformed_and_oversized_jobs_are_refused_and_leave_nothing(self):
        client = await self.serve(max_job_bytes=5000)
        sizes = [len(data) for data in self.photos]
        bad = {
            "not json": body(self.photos, b"photos"),
            "nested": body(self.photos, b"[" * 100_000),
            "not an object": body(self.photos, b"[]"),
            "missing field": body(self.photos, b'{"version": 1}'),
            "unknown field": body(self.photos, command="rm"),
            "version": body(self.photos, version=2),
            "frame rate": body(self.photos, fps=24),
            "frame rate type": body(self.photos, fps="12"),
            "no photos": body([]),
            "size type": body(self.photos, sizes=[*sizes[:2], True]),
            "negative size": body(self.photos, sizes=[*sizes[:2], -1]),
            "empty photo": body(self.photos, sizes=[*sizes[:2], 0]),
            "photo over 8 MiB": body(self.photos, sizes=[*sizes[:2], 8 * 1024**2 + 1]),
            "job over the limit": body(self.photos, sizes=[2000, 2000, 2000]),
            "too many photos": body(self.photos, sizes=[1] * (renderer.MAX_PHOTOS + 1)),
            "output limit": body(self.photos, max_output_bytes=0),
            "extra bytes": body(self.photos) + b"more",
            "empty manifest": bytes(4),
            "manifest over the limit": (renderer.MAX_MANIFEST_BYTES + 1).to_bytes(4) + b"{",
        }
        for name, data in bad.items():
            with self.subTest(name):
                response = await client.put(f"/v1/jobs/{JOB}/1", data=data)
                self.assertEqual(response.status, 422, await response.text())
                self.assertEqual((await client.get(f"/v1/jobs/{JOB}/1")).status, 404)
                self.assert_scratch_is_empty()
        for path in ("/", "/v1/jobs/../1", f"/v1/jobs/{JOB}/0", f"/v1/jobs/{JOB.upper()}/1",
                     f"/v1/jobs/{JOB}/1/photos"):
            self.assertEqual((await client.get(path)).status, 404, path)

    async def test_refuses_a_job_that_does_not_fit_in_scratch(self):
        client = await self.serve()
        with patch.object(renderer.shutil, "disk_usage") as disk_usage:
            disk_usage.return_value.free = 1000
            response = await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
        self.assertEqual(response.status, 507)
        self.assert_scratch_is_empty()

    async def test_an_upload_that_stops_early_frees_the_renderer(self):
        client = await self.serve(upload_idle_seconds=0.3)
        whole = body(self.photos)

        async def stalls():
            yield whole[:-100]
            await asyncio.sleep(2)

        async def breaks():
            yield whole[:-100]
            raise ConnectionError

        response = await client.put(f"/v1/jobs/{JOB}/1", data=whole[:-100])
        self.assertEqual(response.status, 400)
        try:
            response = await client.put(f"/v1/jobs/{JOB}/1", data=stalls())
            self.assertEqual(response.status, 408)
        except ClientError:
            pass  # The refusal can close the connection before the client has read it.
        with self.assertRaises((ClientError, ConnectionError)):
            await client.put(f"/v1/jobs/{JOB}/1", data=breaks())
        async with asyncio.timeout(5):
            while client.app[renderer._RENDERER].current is not None:
                await asyncio.sleep(0.02)
        self.assert_scratch_is_empty()
        response = await client.put(f"/v1/jobs/{JOB}/1", data=whole)
        self.assertEqual(response.status, 202)
        self.assertEqual((await self.finished(client))["state"], "complete")

    async def test_bad_photos_and_short_videos_fail_without_a_result(self):
        client = await self.serve()

        async def failure(data: bytes, attempt: int) -> str:
            await client.put(f"/v1/jobs/{JOB}/{attempt}", data=data)
            status = await self.finished(client, attempt=attempt)
            self.assertEqual((status["state"], status["size"], status["sha256"]), ("failed", 0, ""))
            self.assertEqual((await client.get(f"/v1/jobs/{JOB}/{attempt}/result")).status, 409)
            job = client.app[renderer._RENDERER].current
            await asyncio.wait([job.task])
            self.assertEqual(list(job.folder.iterdir()), [])
            await client.delete(f"/v1/jobs/{JOB}/{attempt}")
            return status["error"]

        # Depending on its version, FFmpeg stops with an error or skips the cut-off photo.
        broken = [self.photos[0], self.photos[1][:300], self.photos[2]]
        self.assertRegex(await failure(body(broken), 1), "encode failed|instead of 3")
        self.assertIn("ffmpeg encode failed", await failure(body([b"not a photo"]), 2))
        noise = [Image.effect_noise((1600, 1200), 90) for _ in range(6)]
        large = []
        for image in noise:
            output = BytesIO()
            image.save(output, "JPEG")
            large.append(output.getvalue())
        self.assertRegex(await failure(body(large, max_output_bytes=100_000), 3),
                         "larger than 100000 bytes|instead of 6")
        with self.fake_ffmpeg('for output; do :; done; head -c 100001 /dev/zero > "$output"\n'):
            self.assertIn("larger than 100000 bytes",
                          await failure(body(self.photos, max_output_bytes=100_000), 5))
        with patch.object(video, "decoded_frames", return_value=2):
            self.assertIn("2 frames instead of 3", await failure(body(self.photos), 4))

    async def test_deleting_a_running_job_kills_the_encoder(self):
        pid = self.root / "pid"
        client = await self.serve()
        with self.fake_ffmpeg(f"echo $$ > {pid}.new && mv {pid}.new {pid} && exec sleep 60\n"):
            await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
            async with asyncio.timeout(5):
                while not pid.exists():
                    await asyncio.sleep(0.02)
            self.assertEqual((await client.get(f"/v1/jobs/{JOB}/1/result")).status, 409)
            await client.delete(f"/v1/jobs/{JOB}/1")
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        self.assert_scratch_is_empty()

    async def test_rendering_has_a_deadline(self):
        client = await self.serve(minimum_render_seconds=0.2, render_seconds_per_photo=0)
        with self.fake_ffmpeg("exec sleep 60\n"):
            await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
            self.assertIn("took longer", (await self.finished(client))["error"])

    async def test_a_job_the_app_forgot_expires(self):
        client = await self.serve(silent_seconds=0.3)
        await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
        await self.finished(client)
        async with asyncio.timeout(5):
            while client.app[renderer._RENDERER].current is not None:
                await asyncio.sleep(0.05)
        self.assert_scratch_is_empty()

    async def test_a_restart_forgets_the_job_and_clears_its_files(self):
        left = self.scratch / "job-left"
        left.mkdir(parents=True)
        (left / "video.mp4").write_bytes(b"old")
        client = await self.serve()
        self.assert_scratch_is_empty()
        with self.fake_ffmpeg("exec sleep 60\n"):
            await client.put(f"/v1/jobs/{JOB}/1", data=body(self.photos))
            await client.close()
        self.assert_scratch_is_empty()


class TlsTest(unittest.IsolatedAsyncioTestCase):
    def certificate(self, name: str, usage: str, folder: str = ".") -> tuple[Path, Path]:
        certificate, key = (self.root / folder / f"{name}.{kind}" for kind in ("crt", "key"))
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-noenc", "-days", "30", "-subj", f"/CN={name}", "-addext", f"extendedKeyUsage={usage}",
             "-addext", "subjectAltName=DNS:localhost",
             "-addext", "basicConstraints=critical,CA:FALSE", "-keyout", key, "-out", certificate],
            check=True, capture_output=True)
        return certificate, key

    async def test_only_the_pinned_client_certificate_gets_in(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        server_cert, server_key = self.certificate("server", "serverAuth")
        client_cert, client_key = self.certificate("client", "clientAuth")
        # The same name does not help: the certificate itself is pinned.
        (self.root / "stranger").mkdir()
        stranger_cert, stranger_key = self.certificate("client", "clientAuth", "stranger")

        nobody = self.root / "nobody.crt"
        nobody.write_text("\n")

        runner = web.AppRunner(renderer.create_app(renderer.Settings(self.root / "scratch")))
        self.addAsyncCleanup(runner.cleanup)
        await runner.setup()
        for clients in (client_cert, nobody):
            await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=renderer.tls_context(
                server_cert, server_key, clients)).start()
        port, closed_port = (address[1] for address in runner.addresses)

        async def status(pair, trusted, port=port) -> int:
            context = ssl.create_default_context(cafile=trusted)
            if pair is not None:
                context.load_cert_chain(*pair)
            async with ClientSession() as session:
                async with session.get(f"https://localhost:{port}/v1/jobs/{JOB}/1",
                                       ssl=context) as response:
                    return response.status

        self.assertEqual(await status((client_cert, client_key), server_cert), 404)
        for name, pair, trusted in (
            ("no certificate", None, server_cert),
            ("another certificate", (stranger_cert, stranger_key), server_cert),
            ("another server", (client_cert, client_key), stranger_cert),
        ):
            with self.subTest(name), self.assertRaises(ClientError):
                await status(pair, trusted)
        for pair in (None, (client_cert, client_key)):
            with self.subTest("nobody is trusted yet"), self.assertRaises(ClientError):
                await status(pair, server_cert, closed_port)

    async def test_the_health_port_serves_nothing_else(self):
        async with TestClient(TestServer(renderer.create_health_app())) as client:
            self.assertEqual((await client.get("/health")).status, 200)
            self.assertEqual((await client.get(f"/v1/jobs/{JOB}/1")).status, 404)


if __name__ == "__main__":
    unittest.main()

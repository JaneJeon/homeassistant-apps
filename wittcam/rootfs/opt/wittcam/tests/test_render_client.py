"""The connection to the renderer: certificates and the option values people paste."""

import logging
from pathlib import Path
import ssl
import stat
import subprocess
import tempfile
import unittest

from aiohttp.test_utils import TestServer

from fake_renderer import FakeRenderer
from render_client import (
    RenderClient,
    RendererUnavailable,
    client_certificate,
    public_certificate,
    tls_context,
)
from server import Options, _render_client


class CertificateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def renderer_certificate(self, name):
        folder = self.root / name
        folder.mkdir()
        key, certificate = folder / "tls.key", folder / "tls.crt"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc", "-days", "30",
             "-subj", "/CN=renderer", "-addext", "extendedKeyUsage=serverAuth",
             "-addext", "subjectAltName=DNS:localhost", "-keyout", key, "-out", certificate],
            check=True, capture_output=True,
        )  # fmt: skip
        return certificate, key

    def test_the_app_makes_one_private_key_and_keeps_it(self):
        path = client_certificate(self.root)
        content = path.read_bytes()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(client_certificate(self.root).read_bytes(), content)
        self.assertEqual(list(self.root.iterdir()), [path])
        public = public_certificate(path)
        self.assertNotIn("PRIVATE", public)
        self.assertIn(public.split("\n")[1][:40].encode(), content)

    async def test_both_sides_must_have_the_pinned_certificate(self):
        client = client_certificate(self.root)
        certificate, key = self.renderer_certificate("renderer")
        impostor, impostor_key = self.renderer_certificate("impostor")
        (self.root / "other").mkdir()
        stranger = client_certificate(self.root / "other")
        (self.root / "client.crt").write_text(public_certificate(client))

        async def ask(own, trusted, served=(certificate, key)):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_cert_chain(*served)
            context.load_verify_locations(self.root / "client.crt")
            server = TestServer(FakeRenderer().app, scheme="https")
            await server.start_server(ssl=context)
            renderer = RenderClient(
                f"https://localhost:{server.port}/", tls_context(own, trusted)
            )
            try:
                return await renderer.status("a", 1)
            finally:
                await renderer.close()
                await server.close()

        pinned = certificate.read_text()
        self.assertIsNone(await ask(client, pinned))
        # A form field can replace the line breaks of a pasted certificate.
        self.assertIsNone(await ask(client, pinned.strip().replace("\n", " ")))
        with self.assertRaises(RendererUnavailable):
            await ask(stranger, pinned)
        with self.assertRaises(RendererUnavailable):
            await ask(client, pinned, (impostor, impostor_key))

    def test_wrong_options_never_stop_the_app(self):
        certificate = self.renderer_certificate("renderer")[0].read_text()
        url = "https://wittcam-render.home.arpa:8443"

        def connect(renderer_url, renderer_certificate):
            options = Options(
                "token",
                renderer_url=renderer_url,
                renderer_certificate=renderer_certificate,
            )
            return _render_client(options, self.root / "data")

        with self.assertLogs(level=logging.INFO) as logs:
            self.assertEqual(connect(url, certificate).url, url)
            for wrong in (
                ("", ""),
                (url, ""),
                ("", certificate),
                (url, "certificate"),
                (url, certificate.replace("M", "!")),
                ("http://wittcam-render.home.arpa", certificate),
                (f"{url}/v1", certificate),
            ):
                self.assertIsNone(connect(*wrong), wrong)
        output = "\n".join(logs.output)
        self.assertIn("BEGIN CERTIFICATE", output)
        self.assertNotIn("PRIVATE", output)


if __name__ == "__main__":
    unittest.main()

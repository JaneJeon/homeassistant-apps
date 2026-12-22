"""Send photos to the renderer on the cluster and fetch the finished video.

Both sides pin the other's certificate, so there is no certificate authority to look after.
The app makes its own key, which never leaves this machine.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import ssl
import subprocess
import tempfile

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, TCPConnector

_LOGGER = logging.getLogger(__name__)

MANIFEST_VERSION = 1
_CHUNK = 256 * 1024
# A lost node leaves a connection hanging, so nothing may wait forever.
_TIMEOUT = ClientTimeout(total=None, sock_connect=10, sock_read=60)
_SLOWEST_UPLOAD = 1024**2  # Bytes a second.


class RendererUnavailable(Exception):
    """The renderer cannot be used right now. Nothing is wrong with the job."""


class RenderFailed(Exception):
    """The renderer could not make a correct video from these photos."""


class PhotoUnavailable(Exception):
    """A photo that belongs in the video can no longer be read."""


def client_certificate(folder: Path) -> Path:
    """Return the file with this app's key and certificate, made on first use."""
    path = folder / "render-client.pem"
    if path.exists():
        return path
    with tempfile.TemporaryDirectory(prefix=".render-client-", dir=folder) as scratch:
        key, certificate = Path(scratch) / "key", Path(scratch) / "certificate"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc", "-days", "3650",
             "-subj", "/CN=wittcam", "-addext", "extendedKeyUsage=clientAuth",
             "-keyout", str(key), "-out", str(certificate)],
            check=True, capture_output=True, timeout=60,
        )  # fmt: skip
        both = Path(scratch) / "both"
        with open(os.open(both, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(key.read_bytes() + certificate.read_bytes())
            file.flush()
            os.fsync(file.fileno())
        os.replace(both, path)
    return path


def public_certificate(path: Path) -> str:
    """Return the part of the file that the renderer needs. It is not a secret."""
    return ssl.DER_cert_to_PEM_cert(_certificate_der(path.read_text()))


def _certificate_der(pem: str) -> bytes:
    # The options form can turn the line breaks of a pasted certificate into spaces.
    match = re.search(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", pem, re.S)
    if match is None:
        raise ValueError("renderer_certificate must be a PEM certificate")
    lines = "\n".join(match[1].split())
    return ssl.PEM_cert_to_DER_cert(
        f"-----BEGIN CERTIFICATE-----\n{lines}\n-----END CERTIFICATE-----"
    )


def tls_context(client: Path, renderer_certificate: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_verify_locations(cadata=_certificate_der(renderer_certificate))
    context.load_cert_chain(client)
    return context


def build_manifest(fps: int, photos: list[Path], max_output_bytes: int) -> bytes:
    sizes = []
    for photo in photos:
        if photo.is_symlink() or not photo.is_file():
            raise PhotoUnavailable(f"The photo {photo.parent.name}/{photo.name} is missing.")
        sizes.append(photo.stat().st_size)
    return json.dumps(
        {
            "version": MANIFEST_VERSION,
            "fps": fps,
            "sizes": sizes,
            "max_output_bytes": max_output_bytes,
        }
    ).encode()


async def _error(response: ClientResponse) -> dict:
    try:
        data = await response.json()
    except (ClientError, ValueError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("error"), str):
        return {"error": f"HTTP status {response.status}"}
    return data


class RenderClient:
    def __init__(self, url: str, context: ssl.SSLContext | None) -> None:
        self.url = url.rstrip("/")
        self._context = context
        self._session: ClientSession | None = None

    def _request(self, method: str, job: str, attempt: int, suffix: str = "", **options):
        if self._session is None:
            connector = TCPConnector(ssl=self._context if self._context else True)
            self._session = ClientSession(connector=connector, timeout=_TIMEOUT)
        return self._session.request(
            method, f"{self.url}/v1/jobs/{job}/{attempt}{suffix}", **options
        )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def status(self, job: str, attempt: int) -> dict | None:
        """Return what the renderer knows about this attempt, or None if it has no such job."""
        try:
            async with self._request("GET", job, attempt) as response:
                if response.status == 404:
                    return None
                if response.status != 200:
                    raise RendererUnavailable((await _error(response))["error"])
                data = await response.json()
        except (ClientError, TimeoutError, OSError, ValueError) as err:
            raise RendererUnavailable(_reason(err)) from err
        if not isinstance(data, dict) or (data.get("job"), data.get("attempt")) != (job, attempt):
            raise RendererUnavailable("The renderer answered for another job.")
        return data

    async def send(self, job: str, attempt: int, manifest: bytes, photos: list[Path]) -> None:
        """Upload one job. Returns once the renderer has all of it."""
        sizes = json.loads(manifest)["sizes"]
        problem: list[PhotoUnavailable] = []

        async def body() -> AsyncIterator[bytes]:
            yield len(manifest).to_bytes(4) + manifest
            for photo, size in zip(photos, sizes, strict=True):
                try:
                    data = await asyncio.to_thread(photo.read_bytes)
                    if len(data) != size:
                        raise OSError("its size changed")
                except OSError as err:
                    name = f"{photo.parent.name}/{photo.name}"
                    problem.append(PhotoUnavailable(f"Could not read the photo {name}: {err}"))
                    raise problem[0] from err
                yield data

        for retry in (False, True):
            try:
                async with (
                    asyncio.timeout(600 + sum(sizes) / _SLOWEST_UPLOAD),
                    self._request("PUT", job, attempt, data=body()) as response,
                ):
                    if response.status in (200, 202):
                        return
                    answer = await _error(response)
            except (ClientError, TimeoutError, OSError, PhotoUnavailable) as err:
                if problem:
                    raise problem[0] from err
                raise RendererUnavailable(_reason(err)) from err
            if response.status == 422:
                raise RenderFailed(answer["error"])
            active = answer.get("active")
            if retry or response.status != 409 or not isinstance(active, dict):
                raise RendererUnavailable(answer["error"])
            # Only this app sends jobs, and it works on one at a time. Another job there is one
            # that was cancelled or replaced while the renderer could not be reached.
            await self.delete(str(active.get("job")), int(active.get("attempt") or 0))

    async def fetch(
        self, job: str, attempt: int, target: Path, size: int, sha256: str
    ) -> None:
        """Stream the video into target and check it against the renderer's numbers."""
        digest, received = hashlib.sha256(), 0
        with target.open("wb") as file:
            try:
                async with self._request("GET", job, attempt, "/result") as response:
                    if response.status != 200:
                        raise RendererUnavailable((await _error(response))["error"])
                    async for chunk in response.content.iter_chunked(_CHUNK):
                        received += len(chunk)
                        if received > size:
                            raise RenderFailed("The video is larger than the renderer said.")
                        digest.update(chunk)
                        await asyncio.to_thread(file.write, chunk)
            except (ClientError, TimeoutError) as err:
                raise RendererUnavailable(_reason(err)) from err
            if (received, digest.hexdigest()) != (size, sha256):
                raise RenderFailed("The video arrived damaged.")
            file.flush()
            await asyncio.to_thread(os.fsync, file.fileno())

    async def delete(self, job: str, attempt: int) -> None:
        try:
            async with self._request("DELETE", job, attempt) as response:
                await response.read()
        except (ClientError, TimeoutError, OSError) as err:
            raise RendererUnavailable(_reason(err)) from err


def _reason(err: BaseException) -> str:
    return str(err) or type(err).__name__

"""A renderer that speaks the real protocol and misbehaves on request."""

import asyncio
import hashlib
import json

from aiohttp import web


class FakeRenderer:
    def __init__(self):
        self.job = None  # (id, attempt)
        self.state = {}
        self.video = b""
        self.received = []  # (id, attempt, fps, photos) of every complete upload
        self.deleted = []
        self.offline = False
        self.hold = False  # Keep new jobs running until finish() is called.
        self.failures = []  # Errors for the next renders.
        self.changes = {}  # Wrong values to report with a finished video.
        self.cut_upload_after = None
        self.app = web.Application(middlewares=[self.network], client_max_size=10**8)
        path = "/v1/jobs/{job}/{attempt}"
        self.app.add_routes(
            [
                web.put(path, self.put),
                web.get(path, self.get),
                web.get(path + "/result", self.result),
                web.delete(path, self.delete),
            ]
        )

    @web.middleware
    async def network(self, request, handler):
        if self.offline:
            request.transport.close()
            return web.Response()
        return await handler(request)

    @staticmethod
    def identity(request):
        return request.match_info["job"], int(request.match_info["attempt"])

    def restart(self):
        self.job = None

    async def put(self, request):
        identity = self.identity(request)
        if self.job is not None:
            active = {"job": self.job[0], "attempt": self.job[1]}
            return web.json_response({"error": "busy", "active": active}, status=409)
        if self.cut_upload_after is not None:
            await request.content.readexactly(self.cut_upload_after)
            self.cut_upload_after = None
            request.transport.close()
            return web.Response()
        raw = await request.content.readexactly(
            int.from_bytes(await request.content.readexactly(4))
        )
        manifest = json.loads(raw)
        photos = [await request.content.readexactly(size) for size in manifest["sizes"]]
        assert not await request.content.read()
        self.received.append((*identity, manifest["fps"], photos))
        self.job = identity
        self.video = b"video of " + b"+".join(photos)
        self.state = {
            "job": identity[0],
            "attempt": identity[1],
            "state": "running",
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "frames": len(photos),
            "size": len(self.video),
            "sha256": hashlib.sha256(self.video).hexdigest(),
            "error": "",
        }
        if not self.hold:
            self.finish()
        return web.json_response(self.state, status=202)

    def finish(self):
        if self.failures:
            self.state.update(state="failed", error=self.failures.pop(0))
        else:
            self.state.update({"state": "complete", **self.changes})

    async def get(self, request):
        if self.identity(request) != self.job:
            return web.json_response({"error": "no such job"}, status=404)
        return web.json_response(self.state)

    async def result(self, request):
        return web.Response(body=self.video)

    async def delete(self, request):
        self.deleted.append(self.identity(request))
        if self.identity(request) == self.job:
            self.job = None
        return web.Response(status=204)


async def until(condition, seconds=5):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)

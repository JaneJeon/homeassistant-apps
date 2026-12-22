"""The authenticated app API for Home Assistant's WittCam integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import hmac
from ipaddress import ip_address
import json
import logging
from math import isfinite
from pathlib import Path
import re
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import ClientSession, TCPConnector, web
from astral import Observer

from archive import ORIGINAL_RETENTION_DAYS, ArchiveError
from client import CameraError, WittcamClient
from import_archive import prepare
from recorder import ExportBusy, ExportNotCancelled, Recorder, Status
from render_client import (
    RenderClient,
    client_certificate,
    public_certificate,
    tls_context,
)

_LOGGER = logging.getLogger(__name__)
_OPTIONS = Path("/data/options.json")
_WORK_DIR = Path("/data/wittcam")
_MEDIA_DIR = Path("/media/WittCam")
_PORT = 8098


@dataclass(frozen=True)
class Options:
    api_token: str = field(repr=False)
    active: bool = False
    host: str | None = None
    observer: Observer | None = None
    zone: ZoneInfo | None = None
    renderer_url: str = ""
    renderer_certificate: str = ""

    @classmethod
    def read(cls, path: Path) -> Options:
        with path.open() as source:
            config = json.load(source)
        if not isinstance(config, dict):
            raise ValueError("App options must be a JSON object")
        active = config.get("active", False)
        if type(active) is not bool:
            raise ValueError("active must be true or false")
        token = config.get("api_token", "")
        if not isinstance(token, str) or (token and not re.fullmatch(r"[!-~]+", token)):
            raise ValueError("Set an api_token without spaces")
        if not active:
            return cls(token)
        if not token:
            raise ValueError("Set an api_token before enabling camera access")

        try:
            host = config["host"]
            if not isinstance(host, str) or "%" in host:
                raise ValueError
            address = ip_address(host)
        except (KeyError, ValueError):
            raise ValueError("host must be the HP10 IP address") from None

        try:
            latitude, longitude, elevation = (
                config[key] for key in ("latitude", "longitude", "elevation")
            )
            if any(
                type(value) not in (int, float) or not isfinite(value)
                for value in (latitude, longitude, elevation)
            ):
                raise ValueError
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError
        except (KeyError, ValueError, OverflowError):
            raise ValueError(
                "Set valid latitude, longitude, and elevation options"
            ) from None

        try:
            zone = ZoneInfo(config["timezone"])
        except (KeyError, ValueError, TypeError, ZoneInfoNotFoundError):
            raise ValueError("Set a valid IANA timezone") from None

        origin_host = f"[{address}]" if address.version == 6 else str(address)
        return cls(
            token,
            True,
            origin_host,
            Observer(latitude, longitude, elevation),
            zone,
            str(config.get("renderer_url") or ""),
            str(config.get("renderer_certificate") or ""),
        )


def _render_client(options: Options, work_dir: Path) -> RenderClient | None:
    """Set up the renderer connection. A mistake here must not stop the photos."""
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        certificate = client_certificate(work_dir)
        _LOGGER.info(
            "This app's certificate, for the renderer to trust:\n%s",
            public_certificate(certificate),
        )
        if not options.renderer_url and not options.renderer_certificate:
            _LOGGER.warning("No renderer is configured. New videos wait in the queue.")
            return None
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]+)?/?", options.renderer_url):
            raise ValueError("renderer_url must look like https://host:port")
        context = tls_context(certificate, options.renderer_certificate)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        _LOGGER.error("Could not set up the renderer. New videos wait: %s", err)
        return None
    return RenderClient(options.renderer_url, context)


def _date_field(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value
    ):
        raise ValueError("Enter a date in YYYY-MM-DD format.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("Enter a valid calendar date.") from None


def _time_field(value: object) -> time:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?", value
    ):
        raise ValueError("Enter a local time such as 09:00:00.")
    try:
        return time.fromisoformat(value)
    except ValueError:
        raise ValueError("Enter a valid local time.") from None


def _export_range(
    data: dict, zone: ZoneInfo, today: date
) -> tuple[datetime, datetime, bool]:
    if "start_date" not in data or data.keys() - {
        "start_date",
        "end_date",
        "start_time",
        "end_time",
        "daily",
    }:
        raise ValueError(
            "Enter a start date and optional end date, times, or daily selection."
        )
    daily = data.get("daily", False)
    if type(daily) is not bool:
        raise ValueError("daily must be true or false.")

    first_day = _date_field(data["start_date"])
    last_day = _date_field(data["end_date"]) if "end_date" in data else first_day
    first_time = _time_field(data["start_time"]) if "start_time" in data else time.min
    last_time = _time_field(data["end_time"]) if "end_time" in data else time.max
    if (first_day, first_time) > (last_day, last_time):
        raise ValueError("The end must be on or after the start.")
    if (last_day - first_day).days > ORIGINAL_RETENTION_DAYS:
        raise ValueError(
            f"The start and end dates must be at most {ORIGINAL_RETENTION_DAYS} days apart."
        )

    oldest = today - timedelta(days=ORIGINAL_RETENTION_DAYS)
    if first_day < oldest or last_day > today:
        raise ValueError(f"Choose dates from {oldest} through {today}.")

    # Include both instances of the repeating hour and reject a skipped local hour.
    start = datetime.combine(first_day, first_time, zone).replace(fold=0)
    end = datetime.combine(last_day, last_time, zone).replace(fold=1)
    for endpoint in (start, end):
        local = endpoint.astimezone(UTC).astimezone(zone)
        if local.replace(tzinfo=None) != endpoint.replace(tzinfo=None):
            raise ValueError(f"{endpoint:%Y-%m-%d %H:%M:%S} did not occur in {zone}.")
    return start, end, daily


async def _body(request: web.Request) -> dict:
    try:
        data = json.loads(await request.read())
    except (ValueError, UnicodeError):
        raise ValueError("Enter a valid JSON object.") from None
    if not isinstance(data, dict):
        raise ValueError("Enter a valid JSON object.")
    return data


_STATUS = web.AppKey("status", Status)
_RECORDER = web.AppKey("recorder", Recorder)


def _error(message: str, status: int) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _active(request: web.Request) -> Recorder:
    recorder = request.app.get(_RECORDER)
    if recorder is None:
        raise web.HTTPServiceUnavailable(reason="The WittCam app is in standby.")
    if recorder.stopping:
        raise web.HTTPServiceUnavailable(reason="The WittCam app is stopping.")
    return recorder


async def _health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def _status(request: web.Request) -> web.Response:
    return web.json_response(
        request.app[_STATUS].data, headers={"Cache-Control": "no-store"}
    )


async def _camera(request: web.Request) -> web.Response:
    return web.json_response({"mac": await _active(request).client.async_mac()})


async def _settings(request: web.Request) -> web.Response:
    client = _active(request).client
    if request.method == "GET":
        return web.json_response(await client.async_settings())
    data = await _body(request)
    if data.keys() != {"field", "value"}:
        raise ValueError("Enter one camera setting and its integer value.")
    return web.json_response(await client.async_set(data["field"], data["value"]))


async def _snapshot(request: web.Request) -> web.Response:
    jpeg = await _active(request).client.async_snapshot()
    return web.Response(
        body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"}
    )


async def _export(request: web.Request) -> web.Response:
    recorder = _active(request)
    start, end, daily = _export_range(
        await _body(request), recorder.zone, datetime.now(recorder.zone).date()
    )
    if recorder.stopping:
        raise web.HTTPServiceUnavailable(reason="The WittCam app is stopping.")
    job_id = await recorder.queue_export(start, end, daily)
    return web.json_response({"id": job_id}, status=202)


async def _cancel_export(request: web.Request) -> web.Response:
    await _active(request).cancel_export(request.match_info["id"])
    return web.Response(status=204)


async def _available_days(
    recorder: Recorder, today: date, endpoints=None
) -> tuple[dict[str, int], list[str]]:
    try:
        archive = await recorder._get_archive()
        return await asyncio.to_thread(archive.day_inventory, today, endpoints)
    except (ArchiveError, OSError) as err:
        raise web.HTTPServiceUnavailable(
            reason="The photo archive is unavailable."
        ) from err


async def _days(request: web.Request) -> web.Response:
    recorder = _active(request)
    days, recovered = await _available_days(
        recorder, datetime.now(recorder.zone).date()
    )
    payload = {"timezone": recorder.zone.key, "days": days}
    if recovered:
        payload["recovered_days"] = recovered
    return web.json_response(
        payload,
        headers={"Cache-Control": "no-store"},
    )


async def _calendar_export(request: web.Request) -> web.Response:
    recorder = _active(request)
    data = await _body(request)
    if not {"start_date", "end_date"} <= data.keys() or data.keys() - {
        "start_date",
        "end_date",
        "daily",
    }:
        raise ValueError("Enter a start date, end date, and optional daily selection.")
    today = datetime.now(recorder.zone).date()
    start, end, daily = _export_range(data, recorder.zone, today)
    days, _ = await _available_days(recorder, today, {start.date(), end.date()})
    if start.date().isoformat() not in days or end.date().isoformat() not in days:
        raise ValueError("Both dates must have daylight photos available.")
    if recorder.stopping:
        raise web.HTTPServiceUnavailable(reason="The WittCam app is stopping.")
    job_id = await recorder.queue_export(start, end, daily)
    return web.json_response({"id": job_id}, status=202)


def create_app(
    options: Options, *, work_dir: Path = _WORK_DIR, media_dir: Path = _MEDIA_DIR
) -> web.Application:
    expected = f"Bearer {options.api_token}".encode()

    @web.middleware
    async def authenticated(request: web.Request, handler) -> web.Response:
        if request.method == "GET" and request.path == "/health":
            return await handler(request)
        actual = request.headers.get("Authorization", "").encode(
            "utf-8", errors="replace"
        )
        if not options.api_token or not hmac.compare_digest(actual, expected):
            return _error("Authentication required.", 401)
        try:
            return await handler(request)
        except CameraError as err:
            return _error(str(err), 502)
        except ValueError as err:
            return _error(str(err), 400)
        except ExportBusy:
            return _error("A WittCam export is already queued or running.", 409)
        except ExportNotCancelled:
            return _error("Only an export that waits its turn can be cancelled.", 409)
        except web.HTTPException as err:
            return _error(err.reason, err.status)
        except Exception:
            _LOGGER.exception("Unexpected WittCam app API error")
            return _error("WittCam app API error. See the app log for details.", 500)

    async def runtime(app: web.Application):
        if options.active:
            await asyncio.to_thread(prepare, work_dir)
        status = app[_STATUS] = await asyncio.to_thread(
            Status, work_dir / "status.json"
        )
        if not options.active:
            _LOGGER.info("WittCam app started in standby")
            yield
            return

        render_client = await asyncio.to_thread(_render_client, options, work_dir)
        async with ClientSession(connector=TCPConnector(force_close=True)) as session:
            client = WittcamClient(session, options.host)
            recorder = app[_RECORDER] = Recorder(
                client,
                status,
                work_dir,
                media_dir,
                options.observer,
                options.zone,
                render_client,
            )
            recorder.start()
            _LOGGER.info("WittCam app started with camera access enabled")
            try:
                yield
            finally:
                recorder.stop()
                await recorder.wait_stopped()

    async def shutdown(app: web.Application) -> None:
        recorder = app.get(_RECORDER)
        if recorder is not None:
            recorder.stop()

    app = web.Application(middlewares=[authenticated], client_max_size=4096)
    app.cleanup_ctx.append(runtime)
    app.on_shutdown.append(shutdown)
    app.add_routes(
        [
            web.get("/health", _health),
            web.get("/v1/status", _status),
            web.get("/v1/camera", _camera),
            web.get("/v1/settings", _settings),
            web.put("/v1/settings", _settings),
            web.get("/v1/snapshot", _snapshot),
            web.post("/v1/exports", _export),
            web.delete("/v1/exports/{id}", _cancel_export),
            web.get("/v1/days", _days),
            web.post("/v1/calendar-exports", _calendar_export),
        ]
    )
    return app


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        options = Options.read(_OPTIONS)
    except (OSError, ValueError) as err:
        _LOGGER.error("Could not load WittCam app options: %s", err)
        raise SystemExit(1) from None
    web.run_app(
        create_app(options),
        host="0.0.0.0",
        port=_PORT,
        access_log=None,
        shutdown_timeout=45,
    )

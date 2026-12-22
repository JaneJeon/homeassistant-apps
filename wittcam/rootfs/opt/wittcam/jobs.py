"""The durable queue of videos waiting to be rendered.

Every unfinished video is one row. A row says exactly which photos go into the video and in
which order, so a restart or an outage never changes what was asked for. A row disappears once
its video is published, or when nobody wants the video any more.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import json
import logging
from pathlib import Path
import sqlite3
from threading import Lock
from time import time
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)

EXPORT, DAILY, GROWTH = "export", "daily", "growth"
QUEUED, RUNNING = "queued", "running"
_VERSION = 1
# One row per kind and target, so the same day is never queued twice.
_SCHEMA = f"""
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('{EXPORT}', '{DAILY}', '{GROWTH}')),
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('{QUEUED}', '{RUNNING}')),
    created REAL NOT NULL,
    fps INTEGER NOT NULL,
    photos TEXT NOT NULL,
    details TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    manifest_sha256 TEXT NOT NULL DEFAULT '',
    failures INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    not_before REAL NOT NULL DEFAULT 0,
    UNIQUE (kind, target)
);
PRAGMA user_version = {_VERSION};
"""
_COLUMNS = (
    "id, kind, target, state, created, fps, photos, details,"
    " attempt, manifest_sha256, failures, error, not_before"
)


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    target: str
    state: str
    created: float
    fps: int
    photos: list[str] = field(repr=False)  # Paths inside the archive, in playback order.
    details: dict
    attempt: int = 0  # How many times the photos were sent to the renderer.
    manifest_sha256: str = ""
    failures: int = 0
    error: str = ""
    not_before: float = 0


def _job(row: tuple) -> Job:
    values = list(row)
    values[6], values[7] = json.loads(values[6]), json.loads(values[7])
    return Job(*values)


class JobExists(Exception):
    """A job for the same video is already waiting or rendering."""


class JobGone(Exception):
    """The job was cancelled while something was still working on it."""


class JobQueue:
    """Safe to use from several threads. Every change is on disk before a method returns."""

    def __init__(self, path: Path) -> None:
        self._lock = Lock()
        try:
            self._db = self._open(path)
        except sqlite3.OperationalError:
            raise  # A full or failing disk says nothing about the file itself.
        except sqlite3.DatabaseError as err:
            # Daily and growth videos are queued again from the archive.
            _LOGGER.error("Setting aside an unreadable render queue: %s", err)
            path.replace(path.with_name(f"{path.name}.unreadable"))
            path.with_name(f"{path.name}-journal").unlink(missing_ok=True)
            self._db = self._open(path)

    @staticmethod
    def _open(path: Path) -> sqlite3.Connection:
        db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        try:
            db.execute("PRAGMA journal_mode = DELETE")
            db.execute("PRAGMA synchronous = FULL")
            if (result := db.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
                raise sqlite3.DatabaseError(result)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript(f"BEGIN IMMEDIATE; {_SCHEMA} COMMIT;")
            elif version != _VERSION:
                raise sqlite3.DatabaseError(f"unknown queue version {version}")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _select(self, rest: str, *values) -> list[Job]:
        with self._lock:
            rows = self._db.execute(f"SELECT {_COLUMNS} FROM jobs {rest}", values)
            return [_job(row) for row in rows.fetchall()]

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def add(
        self,
        kind: str,
        target: str,
        fps: int,
        photos: list[str],
        details: dict | None = None,
        *,
        job_id: str | None = None,
    ) -> str:
        """Queue a video. Raises JobExists if the same one is already unfinished."""
        job_id = job_id or uuid4().hex
        values = (job_id, kind, target, QUEUED, time(), fps, json.dumps(photos))
        try:
            with self._transaction() as db:
                if kind == GROWTH:
                    # Only the newest selection is worth rendering.
                    db.execute(
                        "DELETE FROM jobs WHERE kind = ? AND state = ? AND target != ?",
                        (GROWTH, QUEUED, target),
                    )
                db.execute(
                    "INSERT INTO jobs"
                    " (id, kind, target, state, created, fps, photos, details)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (*values, json.dumps(details or {})),
                )
        except sqlite3.IntegrityError:
            raise JobExists(f"{kind} {target}".strip()) from None
        return job_id

    def claim(self, now: float) -> Job | None:
        """Return the job to work on: an interrupted one first, then exports, days and growth.

        The returned state is the one before the claim. RUNNING means that the renderer may
        still have this job from before a restart or an outage.
        """
        with self._transaction() as db:
            row = db.execute(
                f"SELECT {_COLUMNS} FROM jobs WHERE state = ? OR not_before <= ?"
                " ORDER BY state = ? DESC,"
                " CASE kind WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END, created, target LIMIT 1",
                (RUNNING, now, RUNNING, EXPORT, DAILY),
            ).fetchone()
            if row is None:
                return None
            job = _job(row)
            db.execute("UPDATE jobs SET state = ? WHERE id = ?", (RUNNING, job.id))
        return job

    def next_due(self) -> float | None:
        """Return when the earliest delayed job may be tried again."""
        with self._lock:
            return self._db.execute("SELECT min(not_before) FROM jobs").fetchone()[0]

    def start_attempt(self, job: Job, manifest_sha256: str) -> Job:
        """Number the next attempt before the renderer hears about it."""
        job = replace(job, attempt=job.attempt + 1, manifest_sha256=manifest_sha256)
        with self._transaction() as db:
            if not db.execute(
                "UPDATE jobs SET attempt = ?, manifest_sha256 = ? WHERE id = ?",
                (job.attempt, manifest_sha256, job.id),
            ).rowcount:
                raise JobGone(job.id)
        return job

    def requeue(
        self, job: Job, *, not_before: float = 0, failures: int = 0, error: str = ""
    ) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE jobs SET state = ?, not_before = ?, failures = ?, error = ?"
                " WHERE id = ?",
                (QUEUED, not_before, failures, error, job.id),
            )

    def finish(self, job_id: str) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def cancel_export(self, job_id: str, *, even_if_running: bool = False) -> bool:
        """Remove the export unless it is rendering. Returns whether it was removed."""
        states = (QUEUED, RUNNING if even_if_running else QUEUED)
        with self._transaction() as db:
            return bool(
                db.execute(
                    "DELETE FROM jobs WHERE id = ? AND kind = ? AND state IN (?, ?)",
                    (job_id, EXPORT, *states),
                ).rowcount
            )

    def drop_growth(self) -> None:
        with self._transaction() as db:
            db.execute(
                "DELETE FROM jobs WHERE kind = ? AND state = ?", (GROWTH, QUEUED)
            )

    def drop_daily_before(self, day: str) -> None:
        """Forget days whose video would be deleted as soon as it was published."""
        with self._transaction() as db:
            db.execute(
                "DELETE FROM jobs WHERE kind = ? AND state = ? AND target < ?",
                (DAILY, QUEUED, day),
            )

    def holds(self, job_id: str) -> bool:
        return bool(self._select("WHERE id = ?", job_id))

    def export(self) -> Job | None:
        """Return the newest unfinished custom export."""
        rest = "WHERE kind = ? ORDER BY created DESC LIMIT 1"
        return next(iter(self._select(rest, EXPORT)), None)

    def scheduled(self) -> list[Job]:
        return self._select("WHERE kind != ? ORDER BY created, target", EXPORT)

    def photo_folders(self) -> set[str]:
        """Return the archive folders that unfinished videos still need."""
        return {
            photo.rpartition("/")[0] for job in self._select("") for photo in job.photos
        }

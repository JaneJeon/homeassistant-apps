"""Verify and install the legacy WittCam archive before the first capture."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from typing import BinaryIO, Iterator


LOGGER = logging.getLogger(__name__)
IMPORT_MARKER = ".imported-manifest-sha256"
_MANIFEST_LINE = re.compile(rb"(\\?)([0-9a-fA-F]{64}) [ *](.+)")
_MANIFEST_ESCAPE = {b"\\": b"\\", b"n": b"\n", b"r": b"\r"}


class ArchiveImportError(RuntimeError):
    """The app could not safely initialize its archive."""


@contextmanager
def _open_regular(path: Path) -> Iterator[BinaryIO]:
    # Nonblocking mode lets us reject a FIFO even if it replaced a regular file.
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ArchiveImportError(f"Expected a regular file at {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ArchiveImportError(f"Expected a regular file with one link at {path}")
        yield handle


def _require_directory(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ArchiveImportError(f"Expected a directory at {path}")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _unescape(match: re.Match[bytes]) -> bytes:
    try:
        return _MANIFEST_ESCAPE[match[1]]
    except KeyError as exc:
        raise ArchiveImportError("Invalid filename escape in the archive manifest") from exc


def _parse_manifest(data: bytes) -> dict[Path, str]:
    files = {}
    for number, line in enumerate(data.removesuffix(b"\n").split(b"\n"), start=1):
        match = _MANIFEST_LINE.fullmatch(line)
        if not match:
            raise ArchiveImportError(f"Invalid archive manifest line {number}")
        escaped, digest, filename = match.groups()
        if escaped:
            filename = re.sub(rb"\\(.?)", _unescape, filename)
        parts = filename.removeprefix(b"./").split(b"/")
        if any(part in (b"", b".", b"..") or b"\x00" in part for part in parts):
            raise ArchiveImportError(f"Invalid archive path on manifest line {number}")
        path = Path(os.fsdecode(b"/".join(parts)))
        if path in files:
            raise ArchiveImportError(f"Duplicate archive path on manifest line {number}")
        files[path] = digest.decode("ascii").lower()
    return files


def _raise_walk_error(error: OSError) -> None:
    raise error


def _inventory(archive: Path) -> tuple[list[Path], set[Path]]:
    _require_directory(archive)
    directories = []
    files = set()
    has_original = False
    for folder, subfolders, filenames in os.walk(archive, onerror=_raise_walk_error):
        folder = Path(folder)
        relative = folder.relative_to(archive)
        for name in subfolders:
            _require_directory(folder / name)
            directories.append(relative / name)
        for name in filenames:
            info = (folder / name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ArchiveImportError(f"Expected a regular file with one link at {folder / name}")
            file = relative / name
            files.add(file)
            if file.parts[0] == "originals" and file.suffix.lower() == ".jpg" and info.st_size > 0:
                has_original = True
    if not has_original:
        raise ArchiveImportError("The import archive has no originals")
    if Path(IMPORT_MARKER) in files or Path(IMPORT_MARKER) in directories:
        raise ArchiveImportError("The import archive already contains an import marker")
    return directories, files


def _copy_and_verify(source: Path, target: Path, expected: str) -> None:
    with _open_regular(source) as original, target.open("xb") as copy:
        info = os.fstat(original.fileno())
        shutil.copyfileobj(original, copy)
        copy.flush()
        os.utime(copy.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
        os.fsync(copy.fileno())
    with target.open("rb") as copy:
        if hashlib.file_digest(copy, "sha256").hexdigest() != expected:
            raise ArchiveImportError(f"Checksum mismatch for {source.name!r}")


def _initialized(work_dir: Path) -> bool:
    try:
        mode = work_dir.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise ArchiveImportError(f"Expected an archive directory at {work_dir}")
    marker = work_dir / IMPORT_MARKER
    try:
        with _open_regular(marker) as handle:
            content = handle.read(66)
    except FileNotFoundError as exc:
        raise ArchiveImportError(f"Existing archive has no import marker at {work_dir}") from exc
    if not re.fullmatch(rb"[0-9a-f]{64}\n", content):
        raise ArchiveImportError(f"Existing archive has an invalid import marker at {work_dir}")
    _require_directory(work_dir / "originals")
    return True


def _import(work_dir: Path, source: Path) -> None:
    if _initialized(work_dir):
        return
    parent = work_dir.parent
    _require_directory(parent)
    _require_directory(source)
    if source.resolve() in work_dir.resolve().parents:
        raise ArchiveImportError("The app archive must be outside the import source")

    stage = parent / f".{work_dir.name}-import"
    try:
        stage.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ArchiveImportError(f"Import staging already exists at {stage}") from exc
    installed = False
    try:
        if _initialized(work_dir):
            return
        archive = source / "archive"
        with _open_regular(source / "manifest.sha256") as handle:
            manifest = handle.read()
        expected = _parse_manifest(manifest)
        directories, files = _inventory(archive)
        if files != expected.keys():
            missing = len(expected.keys() - files)
            unlisted = len(files - expected.keys())
            raise ArchiveImportError(f"Archive manifest has {missing} missing and {unlisted} unlisted files")

        # Prepare the finished archive and its marker on the same filesystem as the live archive.
        for directory in directories:
            (stage / directory).mkdir()
        for path, digest in expected.items():
            _copy_and_verify(archive / path, stage / path, digest)
        manifest_digest = hashlib.sha256(manifest).hexdigest()
        with (stage / IMPORT_MARKER).open("x", encoding="ascii") as marker:
            marker.write(manifest_digest + "\n")
            marker.flush()
            os.fsync(marker.fileno())
        for directory in reversed(directories):
            _sync_directory(stage / directory)
        _sync_directory(stage)
        if _initialized(work_dir):
            return
        stage.rename(work_dir)
        installed = True
    finally:
        if not installed:
            shutil.rmtree(stage)
    _sync_directory(parent)
    LOGGER.info("WittCam archive import verified %s files, manifest SHA-256 %s", len(files), manifest_digest)


def prepare(work_dir: Path, source: Path = Path("/share/wittcam-import")) -> None:
    """Expose a fully verified archive before the app starts writing to it."""
    try:
        _import(work_dir, source)
    except OSError as exc:
        raise ArchiveImportError(f"Could not import the WittCam archive: {exc}") from exc

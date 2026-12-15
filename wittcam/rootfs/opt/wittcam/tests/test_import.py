import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from import_archive import ArchiveImportError, IMPORT_MARKER, prepare


class ImportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.work_dir = root / "data" / "wittcam"
        self.work_dir.parent.mkdir()
        self.stage = self.work_dir.parent / ".wittcam-import"
        self.source = root / "share" / "wittcam-import"
        self.archive = self.source / "archive"
        self.original = self.archive / "originals" / "2026-12-08" / "frame.jpg"
        self.original.parent.mkdir(parents=True)
        self.original.write_bytes(b"original bytes")
        self.manifest = self.source / "manifest.sha256"
        self.write_manifest(self.original)

    def write_manifest(self, *files):
        lines = []
        for path in files:
            digest = hashlib.sha256(path.read_bytes()).hexdigest().encode()
            name = b"./" + os.fsencode(path.relative_to(self.archive))
            escaped = name.replace(b"\\", b"\\\\").replace(b"\n", b"\\n").replace(b"\r", b"\\r")
            prefix = b"\\" if escaped != name else b""
            lines.append(prefix + digest + b"  " + escaped + b"\n")
        self.manifest.write_bytes(b"".join(lines))

    def assert_refused(self, message):
        with self.assertRaisesRegex(ArchiveImportError, message):
            prepare(self.work_dir, self.source)
        self.assertFalse(self.work_dir.exists())
        self.assertFalse(self.stage.exists())

    def test_copies_every_file_and_empty_directory_and_logs_digest(self):
        metadata = self.archive / "growth-signature"
        metadata.write_bytes(b"signature")
        legacy = self.archive / "frames" / "retry"
        legacy.mkdir(parents=True)
        pending = legacy / "replace\\later\r\n.jpg"
        pending.write_bytes(b"pending bytes")
        empty = self.archive / "verified" / "retry"
        empty.mkdir(parents=True)
        files = (self.original, metadata, pending)
        self.write_manifest(*files)
        digest = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        with self.assertLogs("import_archive", "INFO") as logs:
            prepare(self.work_dir, self.source)

        self.assertIn(f"verified 3 files, manifest SHA-256 {digest}", logs.output[0])
        self.assertEqual((self.work_dir / IMPORT_MARKER).read_text(), digest + "\n")
        self.assertTrue((self.work_dir / empty.relative_to(self.archive)).is_dir())
        self.assertFalse(self.stage.exists())
        for source in files:
            target = self.work_dir / source.relative_to(self.archive)
            self.assertEqual(target.read_bytes(), source.read_bytes())
            self.assertEqual(target.stat().st_mtime_ns, source.stat().st_mtime_ns)

    def test_restart_ignores_source_and_does_not_restore_retained_files(self):
        prepare(self.work_dir, self.source)
        (self.work_dir / self.original.relative_to(self.archive)).unlink()
        newer = self.work_dir / "originals" / "new.jpg"
        newer.write_bytes(b"new capture")

        prepare(self.work_dir, self.source)
        self.assertFalse((self.work_dir / self.original.relative_to(self.archive)).exists())
        self.assertTrue(self.original.exists())
        shutil.rmtree(self.source)
        prepare(self.work_dir, self.source)
        self.assertEqual(newer.read_bytes(), b"new capture")

    def test_missing_manifest_then_retry(self):
        self.manifest.unlink()
        self.assert_refused("manifest.sha256")
        self.write_manifest(self.original)
        prepare(self.work_dir, self.source)
        self.assertTrue((self.work_dir / IMPORT_MARKER).is_file())

    def test_corrupt_source_then_retry(self):
        original = self.original.read_bytes()
        self.original.write_bytes(b"changed since manifest")
        self.assert_refused("Checksum mismatch")
        self.assertEqual(self.original.read_bytes(), b"changed since manifest")
        self.original.write_bytes(original)
        prepare(self.work_dir, self.source)
        self.assertTrue((self.work_dir / IMPORT_MARKER).is_file())

    def test_rejects_corrupt_copy_even_when_source_is_valid(self):
        def corrupt_copy(source, target):
            target.write(source.read() + b"corruption")

        with patch("import_archive.shutil.copyfileobj", side_effect=corrupt_copy):
            self.assert_refused("Checksum mismatch")
        self.assertEqual(self.original.read_bytes(), b"original bytes")

    def test_preserves_unmarked_destination_and_leftover_staging(self):
        self.work_dir.mkdir()
        existing = self.work_dir / "existing"
        existing.write_bytes(b"existing archive")
        with self.assertRaisesRegex(ArchiveImportError, "no import marker"):
            prepare(self.work_dir, self.source)
        self.assertEqual(existing.read_bytes(), b"existing archive")
        shutil.rmtree(self.work_dir)

        self.stage.mkdir()
        leftover = self.stage / "partial"
        leftover.write_bytes(b"previous attempt")
        with self.assertRaisesRegex(ArchiveImportError, "staging already exists"):
            prepare(self.work_dir, self.source)
        self.assertEqual(leftover.read_bytes(), b"previous attempt")
        self.assertFalse(self.work_dir.exists())

    def test_rejects_invalid_marker_in_existing_destination(self):
        self.work_dir.mkdir()
        marker = self.work_dir / IMPORT_MARKER
        marker.write_text("truncated\n")
        with self.assertRaisesRegex(ArchiveImportError, "invalid import marker"):
            prepare(self.work_dir, self.source)
        self.assertEqual(marker.read_text(), "truncated\n")

    def test_refuses_unlisted_and_missing_files(self):
        unlisted = self.archive / "metadata"
        unlisted.write_bytes(b"metadata")
        self.assert_refused("0 missing and 1 unlisted")
        self.write_manifest(self.original, unlisted)
        unlisted.unlink()
        self.assert_refused("1 missing and 0 unlisted")

    def test_refuses_no_originals(self):
        self.original.unlink()
        metadata = self.archive / "growth-signature"
        metadata.write_bytes(b"signature")
        self.write_manifest(metadata)
        self.assert_refused("no originals")

    def test_refuses_traversal_absolute_and_duplicate_paths(self):
        original_line = self.manifest.read_bytes()
        for name in (b"../outside", b"./originals/../outside", b"/absolute"):
            with self.subTest(name=name):
                self.manifest.write_bytes(original_line + b"0" * 64 + b"  " + name + b"\n")
                self.assert_refused("Invalid archive path")
        self.manifest.write_bytes(original_line + original_line.replace(b"  ./", b" *"))
        self.assert_refused("Duplicate archive path")

    def test_refuses_links_and_special_files(self):
        unusual = self.archive / "unusual"
        for create in (
            lambda: unusual.symlink_to(self.original),
            lambda: unusual.symlink_to(self.original.parent, target_is_directory=True),
            lambda: os.link(self.original, unusual),
            lambda: os.mkfifo(unusual),
        ):
            create()
            self.assert_refused("Expected a (regular file|directory)")
            unusual.unlink()

    def test_refuses_symlink_manifest(self):
        actual_manifest = self.source / "unusual"
        self.manifest.rename(actual_manifest)
        self.manifest.symlink_to(actual_manifest)
        self.assert_refused("Expected a regular file")

    def test_refuses_symlink_destination(self):
        self.work_dir.symlink_to(self.archive, target_is_directory=True)
        with self.assertRaisesRegex(ArchiveImportError, "Expected an archive directory"):
            prepare(self.work_dir, self.source)
        self.assertTrue(self.work_dir.is_symlink())
        self.assertEqual(self.original.read_bytes(), b"original bytes")

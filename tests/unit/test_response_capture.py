import asyncio
import hashlib
from pathlib import Path
import tempfile
import unittest

from aiperf.persistence import CaptureError, ResponseCapture


class ResponseCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_redacts_cross_chunk_literals_and_publishes_hash(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "中文 captures"
            capture = ResponseCapture(
                root, max_bytes=1024, secret_literals=(b"synthetic-secret",)
            )
            async with capture:
                await capture.write(b"before synthetic-")
                await capture.write(b"secret after")
            artifact = capture.artifact
            self.assertIsNotNone(artifact)
            self.assertTrue(artifact.complete)
            contents = (root / artifact.storage_ref).read_bytes()
            self.assertEqual(contents, b"before [REDACTED] after")
            self.assertEqual(artifact.sha256, hashlib.sha256(contents).hexdigest())
            self.assertEqual(
                artifact.source_bytes, len(b"before synthetic-secret after")
            )
            self.assertEqual(artifact.size_bytes, len(contents))
            self.assertEqual(list((root / ".staging").iterdir()), [])
            self.assertNotIn("synthetic-secret", repr(capture))

    async def test_redacts_longest_overlapping_literal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(
                root, max_bytes=1024, secret_literals=(b"abc", b"abcdef")
            )
            async with capture:
                for chunk in (b"x-a", b"bcd", b"ef-ab", b"c-y"):
                    await capture.write(chunk)
            self.assertEqual(
                (root / capture.artifact.storage_ref).read_bytes(),
                b"x-[REDACTED]-[REDACTED]-y",
            )

    async def test_failure_publishes_only_partial_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(root, max_bytes=1024, secret_literals=())
            with self.assertRaises(RuntimeError):
                async with capture:
                    await capture.write(b"partial")
                    raise RuntimeError("synthetic failure")
            self.assertFalse(capture.artifact.complete)
            self.assertEqual(
                (root / capture.artifact.storage_ref).read_bytes(), b"partial"
            )

    async def test_source_size_limit_is_explicit_and_staging_is_cleaned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(root, max_bytes=5, secret_literals=())
            with self.assertRaises(CaptureError) as raised:
                async with capture:
                    await capture.write(b"abc")
                    await capture.write(b"def")
            self.assertEqual(raised.exception.code, "CAPTURE_TOO_LARGE")
            self.assertFalse(capture.artifact.complete)
            self.assertEqual(list((root / ".staging").iterdir()), [])

    async def test_redaction_expansion_at_finalization_does_not_silently_succeed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(
                root, max_bytes=1, secret_literals=(b"a", b"longer")
            )
            with self.assertRaises(CaptureError) as raised:
                async with capture:
                    await capture.write(b"a")
            self.assertEqual(raised.exception.code, "CAPTURE_TOO_LARGE")
            self.assertFalse(capture.artifact.complete)
            self.assertNotIn(b"a", (root / capture.artifact.storage_ref).read_bytes())

    async def test_redaction_matches_at_every_possible_chunk_boundary(self) -> None:
        original = b"before synthetic-secret after"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for split in range(len(original) + 1):
                capture = ResponseCapture(
                    root, max_bytes=1024, secret_literals=(b"synthetic-secret",)
                )
                async with capture:
                    await capture.write(original[:split])
                    await capture.write(original[split:])
                self.assertEqual(
                    (root / capture.artifact.storage_ref).read_bytes(),
                    b"before [REDACTED] after",
                )

    async def test_cancellation_marks_already_saved_body_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(root, max_bytes=1024, secret_literals=())
            started = asyncio.Event()

            async def work() -> None:
                async with capture:
                    await capture.write(b"partial")
                    started.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(work())
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(capture.artifact.complete)
            self.assertEqual(list((root / ".staging").iterdir()), [])

    async def test_cannot_reuse_or_write_outside_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            capture = ResponseCapture(Path(temporary), max_bytes=32, secret_literals=())
            with self.assertRaises(CaptureError):
                await capture.write(b"before")
            async with capture:
                await capture.write(b"okay")
            with self.assertRaises(CaptureError):
                await capture.write(b"after")
            with self.assertRaises(CaptureError):
                async with capture:
                    pass

    async def test_invalid_configuration_and_symlink_escape_are_rejected(self) -> None:
        for value in (0, -1, True):
            with self.assertRaises(ValueError):
                ResponseCapture(Path.cwd(), max_bytes=value, secret_literals=())
        with self.assertRaises(ValueError):
            ResponseCapture(Path("relative"), max_bytes=2, secret_literals=())
        with self.assertRaises(ValueError):
            ResponseCapture(Path.cwd(), max_bytes=2, secret_literals=(b"",))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "root"
            outside = Path(temporary) / "outside"
            root.mkdir()
            outside.mkdir()
            try:
                (root / "responses").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable")
            with self.assertRaises(CaptureError):
                async with ResponseCapture(root, max_bytes=32, secret_literals=()):
                    pass
            self.assertEqual(list(outside.iterdir()), [])

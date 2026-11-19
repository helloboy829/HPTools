import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from aiperf.assets import AssetRecord, AssetStore, AssetStoreError


class TrackingStream(io.BytesIO):
    def __init__(self, value: bytes) -> None:
        super().__init__(value)
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


class FailingStream:
    def read(self, size: int = -1) -> bytes:
        raise OSError("sensitive source failure")


class AssetStoreTests(unittest.TestCase):
    def test_asset_record_rejects_inconsistent_hash_size_and_path(self) -> None:
        digest = hashlib.sha256(b"content").hexdigest()
        valid = AssetRecord(digest, digest, 7, "file.bin", f"sha256/{digest[:2]}/{digest}")
        self.assertEqual(valid.size_bytes, 7)

        with self.assertRaises(ValueError):
            AssetRecord(digest, "0" * 64, 7, "file.bin", f"sha256/{digest[:2]}/{digest}")
        with self.assertRaises(ValueError):
            AssetRecord(digest, digest, True, "file.bin", f"sha256/{digest[:2]}/{digest}")
        with self.assertRaises(ValueError):
            AssetRecord(digest, digest, 7, "../file.bin", f"sha256/{digest[:2]}/{digest}")
        with self.assertRaises(ValueError):
            AssetRecord(digest, digest, 7, "bad:name.bin", f"sha256/{digest[:2]}/{digest}")
        with self.assertRaises(ValueError):
            AssetRecord(digest, digest, 7, "file.bin", f"../../{digest}")

    def test_stores_content_addressed_stream_and_returns_verified_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            payload = b"asset payload"
            store = AssetStore(root)

            asset = store.store(io.BytesIO(payload), filename=r"C:\uploads\..\report.pdf", max_bytes=len(payload))

            self.assertEqual(asset.asset_id, hashlib.sha256(payload).hexdigest())
            self.assertEqual(asset.sha256, asset.asset_id)
            self.assertEqual(asset.size_bytes, len(payload))
            self.assertEqual(asset.safe_name, "report.pdf")
            self.assertEqual(asset.storage_ref, f"sha256/{asset.sha256[:2]}/{asset.sha256}")
            self.assertFalse(Path(asset.storage_ref).is_absolute())
            with store.open(asset) as stored:
                self.assertEqual(stored.read(), payload)
            store.verify(asset)

    def test_same_content_shares_storage_but_keeps_each_display_name(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)

            first = store.store(io.BytesIO(b"same"), filename="first.txt", max_bytes=10)
            second = store.store(io.BytesIO(b"same"), filename="second.txt", max_bytes=10)

            self.assertEqual(first.storage_ref, second.storage_ref)
            self.assertEqual(first.asset_id, second.asset_id)
            self.assertEqual(first.safe_name, "first.txt")
            self.assertEqual(second.safe_name, "second.txt")
            self.assertEqual(len(tuple((root / "sha256").rglob("*"))), 2)

    def test_reads_incrementally_and_accepts_empty_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = AssetStore(Path(temporary) / "assets")
            stream = TrackingStream(b"x" * 100)

            with patch("aiperf.assets.store._CHUNK_SIZE", 13):
                asset = store.store(stream, filename="large.bin", max_bytes=100)
            empty = store.store(io.BytesIO(b""), filename="empty.bin", max_bytes=0)

        self.assertTrue(all(size == 13 for size in stream.read_sizes))
        self.assertGreater(len(stream.read_sizes), 1)
        self.assertEqual(asset.size_bytes, 100)
        self.assertEqual(empty.size_bytes, 0)
        self.assertEqual(empty.sha256, hashlib.sha256(b"").hexdigest())

    def test_rejects_oversize_and_cleans_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)

            with self.assertRaises(AssetStoreError) as raised:
                store.store(io.BytesIO(b"too large"), filename="input.txt", max_bytes=3)

            self.assertEqual(raised.exception.code, "ASSET_TOO_LARGE")
            self.assertFalse(any((root / ".staging").iterdir()))
            self.assertFalse((root / "sha256").exists())

    def test_source_failures_are_safe_and_temporary_file_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)

            with self.assertRaises(AssetStoreError) as raised:
                store.store(FailingStream(), filename="input.txt", max_bytes=10)

            self.assertEqual(raised.exception.code, "ASSET_READ_ERROR")
            self.assertTrue(raised.exception.__suppress_context__)
            self.assertNotIn("sensitive source failure", str(raised.exception.to_dict()))
            self.assertFalse(any((root / ".staging").iterdir()))

    def test_staging_cleanup_failure_is_reported_without_exposing_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)
            unlink = Path.unlink

            def fail_for_staging_file(path: Path, *args: object, **kwargs: object) -> None:
                if path.name.startswith("asset-"):
                    raise PermissionError("sensitive staging path")
                unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", fail_for_staging_file):
                with self.assertRaises(AssetStoreError) as raised:
                    store.store(io.BytesIO(b"content"), filename="file.bin", max_bytes=20)

            self.assertEqual(raised.exception.code, "ASSET_CLEANUP_ERROR")
            self.assertEqual(raised.exception.details, {"cleanup_failed": True})
            self.assertNotIn("sensitive", str(raised.exception.to_dict()))

    def test_atomic_replace_fallback_supports_filesystems_without_hardlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)

            with patch("aiperf.assets.store.os.link", side_effect=OSError("link disabled")):
                asset = store.store(io.BytesIO(b"content"), filename="file.bin", max_bytes=20)

            with store.open(asset) as source:
                self.assertEqual(source.read(), b"content")
            self.assertFalse(any((root / ".staging").iterdir()))

    def test_metadata_and_storage_never_use_the_caller_filename_as_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)

            asset = store.store(io.BytesIO(b"content"), filename="../../秘密\nname.txt", max_bytes=20)

            self.assertEqual(asset.safe_name, "秘密name.txt")
            self.assertNotIn("秘密", asset.storage_ref)
            self.assertEqual(len(tuple(path for path in (root / "sha256").rglob("*") if path.is_file())), 1)

    def test_limits_are_required_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = AssetStore(Path(temporary) / "assets")
            with self.assertRaises(TypeError):
                store.store(io.BytesIO(b"x"), filename="x")
            for invalid in (-1, True, 1.5):
                with self.subTest(invalid=invalid):
                    with self.assertRaises((TypeError, ValueError)):
                        store.store(io.BytesIO(b"x"), filename="x", max_bytes=invalid)

    def test_rejects_non_binary_sources_and_invalid_asset_roots(self) -> None:
        with self.assertRaises(ValueError):
            AssetStore(Path("relative-assets"))
        with tempfile.TemporaryDirectory() as temporary:
            store = AssetStore(Path(temporary) / "assets")
            with self.assertRaises(AssetStoreError) as raised:
                store.store(io.StringIO("not bytes"), filename="text.txt", max_bytes=20)
        self.assertEqual(raised.exception.code, "ASSET_READ_ERROR")

    def test_rejects_asset_storage_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / "assets"
            outside = base / "outside"
            outside.mkdir()
            root.mkdir()
            try:
                (root / ".staging").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation is unavailable on this Windows host")

            with self.assertRaises(AssetStoreError) as raised:
                AssetStore(root).store(io.BytesIO(b"content"), filename="file.bin", max_bytes=20)

        self.assertEqual(raised.exception.code, "ASSET_PATH_INVALID")

    def test_store_does_not_close_the_caller_owned_source_stream(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = AssetStore(Path(temporary) / "assets")
            source = io.BytesIO(b"content")

            store.store(source, filename="file.bin", max_bytes=20)

        self.assertFalse(source.closed)

    def test_verify_detects_modified_storage_and_open_checks_size(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)
            asset = store.store(io.BytesIO(b"original"), filename="file.bin", max_bytes=20)
            stored_path = root.joinpath(*asset.storage_ref.split("/"))
            stored_path.write_bytes(b"tampered")

            with self.assertRaises(AssetStoreError) as verify_error:
                store.verify(asset)
            self.assertEqual(verify_error.exception.code, "ASSET_INTEGRITY_ERROR")
            with self.assertRaises(AssetStoreError) as open_error:
                store.open(asset, verify_integrity=True)
            self.assertEqual(open_error.exception.code, "ASSET_INTEGRITY_ERROR")

            wrong_size = AssetRecord(
                asset_id=asset.asset_id,
                sha256=asset.sha256,
                size_bytes=asset.size_bytes - 1,
                safe_name=asset.safe_name,
                storage_ref=asset.storage_ref,
            )
            with self.assertRaises(AssetStoreError) as size_error:
                store.open(wrong_size)

        self.assertEqual(size_error.exception.code, "ASSET_INTEGRITY_ERROR")

    def test_existing_corrupt_hash_object_is_not_silently_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)
            asset = store.store(io.BytesIO(b"content"), filename="file.bin", max_bytes=20)
            stored_path = root.joinpath(*asset.storage_ref.split("/"))
            stored_path.write_bytes(b"corrupt")

            with self.assertRaises(AssetStoreError) as raised:
                store.store(io.BytesIO(b"content"), filename="file.bin", max_bytes=20)

        self.assertEqual(raised.exception.code, "ASSET_INTEGRITY_ERROR")

    def test_concurrent_duplicate_writes_share_one_valid_object(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "assets"
            store = AssetStore(root)
            results: list[AssetRecord] = []
            errors: list[Exception] = []

            def write(name: str) -> None:
                try:
                    results.append(store.store(io.BytesIO(b"same-content"), filename=name, max_bytes=100))
                except Exception as exc:  # capture worker-thread failures for the assertion below
                    errors.append(exc)

            workers = [Thread(target=write, args=(f"case-{index}.bin",)) for index in range(8)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

            stored_files = [path for path in (root / "sha256").rglob("*") if path.is_file()]
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 8)
            self.assertEqual(len({asset.storage_ref for asset in results}), 1)
            self.assertEqual(len(stored_files), 1)
            store.verify(results[0])


if __name__ == "__main__":
    unittest.main()

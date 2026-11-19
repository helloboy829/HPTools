"""Streaming content-addressed asset storage with safe, bounded diagnostics."""

import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import tempfile
from typing import BinaryIO
import unicodedata

from aiperf.assets.models import AssetRecord
from aiperf.errors import AIperfError


_CHUNK_SIZE = 1024 * 1024


class AssetStoreError(AIperfError):
    """Safe, stable error raised by the local asset store."""

    def __init__(self, code: str, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(code, message, details)


class AssetStore:
    """Store immutable assets under SHA-256-derived paths below an explicit root."""

    def __init__(self, root: Path) -> None:
        if not isinstance(root, Path):
            raise TypeError("asset root must be a pathlib.Path")
        if not root.is_absolute():
            raise ValueError("asset root must be an absolute path")
        self._configured_root = root

    @property
    def root(self) -> Path:
        """Return the configured absolute root path."""

        return self._configured_root

    def store(self, source: BinaryIO, *, filename: str, max_bytes: int) -> AssetRecord:
        """Stream a binary source into a staged file and atomically publish it."""

        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            raise TypeError("max_bytes must be an integer")
        if max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        safe_name = _safe_display_name(filename)
        if not callable(getattr(source, "read", None)):
            raise TypeError("source must be a readable binary stream")

        root = self._ensure_root()
        staging = root / ".staging"
        self._ensure_directory(staging, root)
        temporary_path: Path | None = None
        digest = hashlib.sha256()
        total_size = 0
        record: AssetRecord | None = None
        operation_error: AssetStoreError | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(prefix="asset-", dir=staging)
            temporary_path = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as target:
                while True:
                    try:
                        chunk = source.read(_CHUNK_SIZE)
                    except Exception:
                        raise AssetStoreError("ASSET_READ_ERROR", "Asset source could not be read") from None
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise AssetStoreError("ASSET_READ_ERROR", "Asset source did not return binary data")
                    if not chunk:
                        break
                    if isinstance(chunk, memoryview):
                        try:
                            chunk = chunk.cast("B")
                        except (TypeError, ValueError):
                            raise AssetStoreError("ASSET_READ_ERROR", "Asset source did not return byte data") from None
                    total_size += len(chunk)
                    if total_size > max_bytes:
                        raise AssetStoreError("ASSET_TOO_LARGE", "Asset exceeds the configured size limit")
                    digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())

            sha256 = digest.hexdigest()
            record = AssetRecord(
                asset_id=sha256,
                sha256=sha256,
                size_bytes=total_size,
                safe_name=safe_name,
                storage_ref=f"sha256/{sha256[:2]}/{sha256}",
            )
            object_root = root / "sha256"
            self._ensure_directory(object_root, root)
            prefix_directory = object_root / sha256[:2]
            self._ensure_directory(prefix_directory, root)
            destination = prefix_directory / sha256
            try:
                os.link(temporary_path, destination)
            except FileExistsError:
                self.verify(record)
            except (OSError, NotImplementedError):
                if os.name != "nt":
                    raise AssetStoreError("ASSET_WRITE_ERROR", "Asset could not be committed to storage") from None
                try:
                    os.rename(temporary_path, destination)
                except FileExistsError:
                    self.verify(record)
                except OSError:
                    raise AssetStoreError("ASSET_WRITE_ERROR", "Asset could not be committed to storage") from None
        except Exception as exc:
            if isinstance(exc, AssetStoreError):
                operation_error = exc
            else:
                operation_error = AssetStoreError("ASSET_WRITE_ERROR", "Asset could not be written to storage")
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    details = {"cleanup_failed": True}
                    if operation_error is not None:
                        details["operation_error_code"] = operation_error.code
                    operation_error = AssetStoreError(
                        "ASSET_CLEANUP_ERROR",
                        "Asset staging cleanup was incomplete",
                        details,
                    )

        if operation_error is not None:
            raise operation_error
        if record is None:
            raise AssetStoreError("ASSET_WRITE_ERROR", "Asset could not be written to storage")
        return record

    def open(self, asset: AssetRecord, *, verify_integrity: bool = True) -> BinaryIO:
        """Open a stored object; content hash verification is enabled by default."""

        if type(verify_integrity) is not bool:
            raise TypeError("verify_integrity must be a boolean")
        path = self._resolve_asset_path(asset)
        handle: BinaryIO | None = None
        try:
            handle = path.open("rb")
            if os.fstat(handle.fileno()).st_size != asset.size_bytes:
                handle.close()
                handle = None
                raise AssetStoreError("ASSET_INTEGRITY_ERROR", "Stored asset metadata does not match")
            if verify_integrity:
                self._verify_handle(asset, handle)
                handle.seek(0)
            return handle
        except AssetStoreError:
            if handle is not None and not handle.closed:
                handle.close()
            raise
        except FileNotFoundError:
            raise AssetStoreError("ASSET_NOT_FOUND", "Stored asset is unavailable") from None
        except OSError:
            if handle is not None:
                handle.close()
            raise AssetStoreError("ASSET_READ_ERROR", "Stored asset could not be opened") from None

    def verify(self, asset: AssetRecord) -> None:
        """Recompute size and SHA-256 using bounded memory."""

        with self.open(asset, verify_integrity=False) as source:
            self._verify_handle(asset, source)

    def _verify_handle(self, asset: AssetRecord, source: BinaryIO) -> None:
        digest = hashlib.sha256()
        size = 0
        while True:
            try:
                chunk = source.read(_CHUNK_SIZE)
            except OSError:
                raise AssetStoreError("ASSET_READ_ERROR", "Stored asset could not be verified") from None
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
        if size != asset.size_bytes or digest.hexdigest() != asset.sha256:
            raise AssetStoreError("ASSET_INTEGRITY_ERROR", "Stored asset content does not match its hash")

    def _ensure_root(self) -> Path:
        try:
            self._configured_root.mkdir(parents=True, exist_ok=True)
            root = self._configured_root.resolve(strict=True)
        except (OSError, RuntimeError):
            raise AssetStoreError("ASSET_PATH_INVALID", "Asset storage root is unavailable") from None
        if not root.is_dir():
            raise AssetStoreError("ASSET_PATH_INVALID", "Asset storage root is not a directory")
        return root

    def _ensure_directory(self, path: Path, root: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise AssetStoreError("ASSET_PATH_INVALID", "Asset storage directory is unavailable") from None
        if not resolved.is_relative_to(root) or resolved != path:
            raise AssetStoreError("ASSET_PATH_INVALID", "Asset storage directory is outside its root")
        if not resolved.is_dir():
            raise AssetStoreError("ASSET_PATH_INVALID", "Asset storage path is not a directory")

    def _resolve_asset_path(self, asset: AssetRecord) -> Path:
        if not isinstance(asset, AssetRecord):
            raise TypeError("asset must be an AssetRecord")
        root = self._ensure_root()
        parts = PurePosixPath(asset.storage_ref).parts
        if (
            len(parts) != 3
            or parts[0] != "sha256"
            or parts[1] != asset.sha256[:2]
            or parts[2] != asset.sha256
            or PureWindowsPath(asset.storage_ref).is_absolute()
        ):
            raise AssetStoreError("ASSET_PATH_INVALID", "Asset reference is invalid")
        path = root.joinpath(*parts)
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise AssetStoreError("ASSET_NOT_FOUND", "Stored asset is unavailable") from None
        if not resolved.is_relative_to(root) or resolved != path or not path.is_file():
            raise AssetStoreError("ASSET_PATH_INVALID", "Stored asset path is invalid")
        return path


def _safe_display_name(filename: str) -> str:
    if not isinstance(filename, str):
        raise TypeError("filename must be a string")
    normalized = filename.replace("\\", "/")
    basename = PurePosixPath(normalized).name
    filtered = "".join(
        char
        for char in basename
        if unicodedata.category(char)[0] != "C" and char not in '<>:"/\\|?*'
    ).strip(" .")
    return filtered or "asset"

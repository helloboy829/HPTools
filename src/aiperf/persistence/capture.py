"""Bounded response artifacts with streaming known-secret redaction."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import tempfile
from typing import BinaryIO, TypeVar
from uuid import uuid4

from aiperf.errors import AIperfError
from aiperf.persistence.budget import CaptureBudget


_T = TypeVar("_T")
_REPLACEMENT = b"[REDACTED]"


class CaptureError(AIperfError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(
            code, "Response artifact could not be saved", {"reason": reason}
        )


async def _disk_call(
    operation: Callable[..., _T], *args: object, **kwargs: object
) -> _T:
    """Finish an in-progress disk operation before cancellation can close its file."""

    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            raise CaptureError(
                "CAPTURE_WRITE_ERROR", "disk_operation_failed_during_cancel"
            ) from None
        raise


class _SecretRedactor:
    """Match literal byte strings even across transport chunk boundaries."""

    def __init__(self, secrets: tuple[bytes, ...]) -> None:
        self._secrets = tuple(sorted(set(secrets), key=len, reverse=True))
        self._keep = max((len(value) for value in secrets), default=1) - 1
        self._pending = b""

    def push(self, chunk: bytes, *, final: bool = False) -> bytes:
        if not self._secrets:
            return chunk
        data = self._pending + chunk
        end = len(data) if final else max(0, len(data) - self._keep)
        output = bytearray()
        position = 0
        while position < end:
            matched = next(
                (value for value in self._secrets if data.startswith(value, position)),
                None,
            )
            if matched is not None:
                output.extend(_REPLACEMENT)
                position += len(matched)
            else:
                output.append(data[position])
                position += 1
        self._pending = data[position:]
        return bytes(output)


@dataclass(frozen=True, slots=True)
class ResponseArtifact:
    artifact_id: str
    storage_ref: str
    size_bytes: int
    source_bytes: int
    sha256: str
    complete: bool


class ResponseCapture:
    """One explicit capture scope. Publication marks failed/cancelled bodies partial.

    The caller supplies all known secret byte forms before the first chunk.
    This is literal redaction, not arbitrary content classification or a complete
    effect Run/checkpoint/export service. File contents are never logged.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        secret_literals: tuple[bytes, ...],
        budget: CaptureBudget | None = None,
    ) -> None:
        if not isinstance(root, Path) or not root.is_absolute():
            raise ValueError("capture root must be an absolute pathlib.Path")
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("capture max_bytes must be a positive integer")
        if not isinstance(secret_literals, tuple) or any(
            not isinstance(value, bytes) or not 1 <= len(value) <= 65536
            for value in secret_literals
        ):
            raise ValueError(
                "secret literals must be a tuple of nonempty bounded bytes"
            )
        self._root = root
        if budget is not None and (
            not isinstance(budget, CaptureBudget) or budget.root != root.resolve()
        ):
            raise ValueError("capture budget must belong to the same run directory")
        self._budget = budget
        self._reserved = 0
        self._failure_code: str | None = None
        self._max_bytes = max_bytes
        self._redactor = _SecretRedactor(secret_literals)
        self._handle: BinaryIO | None = None
        self._temporary: Path | None = None
        self._destination: Path | None = None
        self._source_bytes = 0
        self._size = 0
        self._digest = hashlib.sha256()
        self._used = False
        self._failed = False
        self._write_lock = asyncio.Lock()
        self.artifact: ResponseArtifact | None = None

    def __repr__(self) -> str:
        return f"ResponseCapture(source_bytes={self._source_bytes}, published={self.artifact is not None})"

    def _open(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        root = self._root.resolve(strict=True)
        for name in (".staging", "responses"):
            directory = root / name
            directory.mkdir(exist_ok=True)
            if directory.resolve(strict=True) != directory or not directory.is_dir():
                raise CaptureError("CAPTURE_PATH_INVALID", "capture_directory_invalid")
        artifact_id = uuid4().hex
        self._destination = root / "responses" / (artifact_id + ".bin")
        descriptor, filename = tempfile.mkstemp(
            prefix="response-", dir=root / ".staging"
        )
        self._temporary = Path(filename)
        self._handle = os.fdopen(descriptor, "wb")

    async def __aenter__(self) -> "ResponseCapture":
        if self._used:
            raise CaptureError("CAPTURE_STATE_ERROR", "capture_cannot_be_reused")
        self._used = True
        try:
            await _disk_call(self._open)
        except BaseException as error:
            # Cancellation during off-thread open still owns the created file.
            await _disk_call(self._discard)
            if isinstance(error, (asyncio.CancelledError, CaptureError)):
                raise
            raise CaptureError(
                "CAPTURE_WRITE_ERROR", "capture_could_not_be_opened"
            ) from None
        return self

    def _discard(self) -> None:
        if self._handle is not None and not self._handle.closed:
            self._handle.close()
        if self._temporary is not None:
            self._temporary.unlink(missing_ok=True)
        if (
            self._budget is not None
            and self._reserved
            and (self._destination is None or not self._destination.exists())
        ):
            self._budget.release(self._reserved)
            self._reserved = 0

    def _write(self, data: bytes) -> None:
        if self._handle is None or self._handle.closed:
            raise CaptureError("CAPTURE_STATE_ERROR", "capture_not_open")
        if self._size + len(data) > self._max_bytes:
            raise CaptureError("CAPTURE_TOO_LARGE", "capture_size_limit_exceeded")
        if self._budget is not None:
            self._budget.consume(len(data))
            self._reserved += len(data)
        self._handle.write(data)
        self._digest.update(data)
        self._size += len(data)

    async def write(self, chunk: bytes) -> None:
        if not isinstance(chunk, bytes):
            raise TypeError("capture chunks must be bytes")
        if self._handle is None or self._handle.closed or self._failed:
            raise CaptureError("CAPTURE_STATE_ERROR", "capture_not_writable")
        async with self._write_lock:
            if self._failed:
                raise CaptureError("CAPTURE_STATE_ERROR", "capture_not_writable")
            self._source_bytes += len(chunk)
            if self._source_bytes > self._max_bytes:
                self._failed = True
                raise CaptureError("CAPTURE_TOO_LARGE", "capture_source_limit_exceeded")
            try:
                await _disk_call(self._write, self._redactor.push(chunk))
            except BaseException as error:
                self._failed = True
                if isinstance(error, (asyncio.CancelledError, AIperfError)):
                    raise
                raise CaptureError(
                    "CAPTURE_WRITE_ERROR", "capture_chunk_failed"
                ) from None

    def _publish(self, complete: bool) -> None:
        assert (
            self._handle is not None
            and self._temporary is not None
            and self._destination is not None
        )
        try:
            self._write(self._redactor.push(b"", final=True))
        except AIperfError as error:
            complete = False
            self._failed = True
            self._failure_code = error.code
            # The already-written redacted prefix remains an explicitly partial
            # artifact. Never publish a raw tail to bypass a quota error.
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        # UUID destinations are reserved with exclusive creation semantics.
        # Use hardlinks when available; Windows rename never replaces a target.
        try:
            os.link(self._temporary, self._destination)
        except (OSError, NotImplementedError):
            if os.name != "nt":
                raise
            os.rename(self._temporary, self._destination)
        self._temporary.unlink(missing_ok=True)
        self.artifact = ResponseArtifact(
            artifact_id=self._destination.stem,
            storage_ref=f"responses/{self._destination.name}",
            size_bytes=self._size,
            source_bytes=self._source_bytes,
            sha256=self._digest.hexdigest(),
            complete=complete,
        )

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            await _disk_call(self._publish, exc_type is None and not self._failed)
        except asyncio.CancelledError:
            # _disk_call waited for publication before propagating cancellation.
            raise
        except Exception:
            await _disk_call(self._discard)
            raise CaptureError(
                "CAPTURE_WRITE_ERROR", "capture_publication_failed"
            ) from None
        if (
            exc_type is None
            and self.artifact is not None
            and not self.artifact.complete
        ):
            raise CaptureError(
                self._failure_code or "CAPTURE_TOO_LARGE",
                "capture_finalization_incomplete",
            )

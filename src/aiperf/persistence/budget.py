"""One Run's shared logical-byte allowance, including prior and orphan files."""

from pathlib import Path
import threading

from aiperf.errors import AIperfError


class CaptureBudgetError(AIperfError):
    def __init__(self, reason: str) -> None:
        super().__init__(
            "CAPTURE_QUOTA_EXCEEDED",
            "Run capture byte allowance is exhausted",
            {"reason": reason},
        )


class CaptureBudget:
    def __init__(self, root: Path, max_bytes: int) -> None:
        if not isinstance(root, Path) or not root.is_absolute():
            raise ValueError("budget root must be an absolute Path")
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("capture budget must be a positive integer")
        self.root = root.resolve()
        self.max_bytes = max_bytes
        self._used = 0
        self._lock = threading.Lock()
        # The caller must hold the RunStore owner lock during scan and use.
        for name in ("responses", ".staging"):
            folder = self.root / name
            if folder.is_symlink():
                raise CaptureBudgetError("unsafe_capture_directory")
            if not folder.exists():
                continue
            for path in folder.iterdir():
                if path.is_symlink() or not path.is_file():
                    raise CaptureBudgetError("unsafe_capture_file")
                self._used += path.stat().st_size
        if self._used > max_bytes:
            raise CaptureBudgetError("existing_files_exceed_allowance")

    @property
    def used_bytes(self) -> int:
        with self._lock:
            return self._used

    def consume(self, count: int) -> None:
        if type(count) is not int or count < 0:
            raise ValueError("capture byte count must be a nonnegative integer")
        with self._lock:
            if self._used + count > self.max_bytes:
                raise CaptureBudgetError("capture_allowance_exhausted")
            self._used += count

    def release(self, count: int) -> None:
        with self._lock:
            if type(count) is not int or not 0 <= count <= self._used:
                raise ValueError("invalid capture allowance release")
            self._used -= count

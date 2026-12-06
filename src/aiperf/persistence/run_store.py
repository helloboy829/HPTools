"""Per-run transactional journal and OS-owned execution lock for local recovery."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import threading

from aiperf.errors import AIperfError


class RunStoreError(AIperfError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(code, "Local run journal operation failed", {"reason": reason})


def canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunStore:
    """An exclusive session. The OS releases ownership after a process crash.

    SQLite persists facts; body files are committed before success records.
    All disk methods may be called in a worker thread, serialized by an RLock.
    """

    def __init__(self, root: Path) -> None:
        if not isinstance(root, Path) or not root.is_absolute():
            raise ValueError("run root must be an absolute Path")
        self.root = root
        self._lock_file = None
        self._db = None
        self._read_only = False
        self._mutex = threading.RLock()

    def __enter__(self) -> "RunStore":
        if self._db is not None:
            raise RunStoreError("RUN_BUSY", "session_already_open")
        self.root.mkdir(parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise RunStoreError("RUN_PATH_INVALID", "symlink_root")
        self.root = self.root.resolve(strict=True)
        lock = self.root / ".owner.lock"
        journal = self.root / "run.sqlite3"
        if any(path.is_symlink() for path in (lock, journal)):
            raise RunStoreError("RUN_PATH_INVALID", "symlink_journal")
        self._lock_file = lock.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self._lock_file.seek(0, os.SEEK_END)
                if self._lock_file.tell() == 0:
                    self._lock_file.write(b"0")
                    self._lock_file.flush()
                self._lock_file.seek(0)
                msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock_file.close()
            self._lock_file = None
            raise RunStoreError("RUN_BUSY", "another_executor_owns_run") from None
        try:
            self._db = sqlite3.connect(journal, check_same_thread=False)
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (
                    case_id TEXT NOT NULL, attempt_index INTEGER NOT NULL,
                    status TEXT NOT NULL, error_code TEXT,
                    started_utc TEXT NOT NULL, finished_utc TEXT, next_retry_utc TEXT,
                    PRIMARY KEY(case_id, attempt_index));
                CREATE TABLE IF NOT EXISTS steps (
                    case_id TEXT NOT NULL, attempt_index INTEGER NOT NULL,
                    step_id TEXT NOT NULL, record TEXT NOT NULL,
                    PRIMARY KEY(case_id, attempt_index, step_id),
                    FOREIGN KEY(case_id, attempt_index) REFERENCES attempts(case_id, attempt_index));
            """)
            self._db.commit()
        except Exception:
            self.__exit__(None, None, None)
            raise RunStoreError("RUN_STORE_ERROR", "journal_open_failed") from None
        return self

    def __exit__(self, *args: object) -> None:
        with self._mutex:
            if self._db is not None:
                self._db.close()
                self._db = None
            if self._lock_file is not None:
                if os.name == "nt":
                    import msvcrt

                    self._lock_file.seek(0)
                    msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
                self._lock_file = None

    @classmethod
    @contextmanager
    def open_history(cls, root: Path):
        """Read a single committed SQLite snapshot without taking ownership of the Run."""
        store = cls(root)
        journal = root / "run.sqlite3"
        try:
            db = sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True, timeout=0.5)
        except sqlite3.Error:
            raise RunStoreError("RUN_STORE_ERROR", "history_open_failed") from None
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            store._db = db
            store._read_only = True
            yield store
        except sqlite3.Error:
            raise RunStoreError("RUN_STORE_ERROR", "history_read_failed") from None
        finally:
            store._db = None
            db.close()

    @contextmanager
    def _transaction(self):
        with self._mutex:
            if self._db is None:
                raise RunStoreError("RUN_STORE_ERROR", "journal_not_open")
            try:
                if self._read_only:
                    yield self._db
                else:
                    with self._db:
                        yield self._db
            except sqlite3.Error:
                raise RunStoreError(
                    "RUN_STORE_ERROR", "journal_transaction_failed"
                ) from None

    def initialize(self, snapshot: dict, *, resume: bool) -> None:
        payload = canonical(snapshot).decode("utf-8")
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self._transaction() as db:
            existing = db.execute(
                "SELECT value FROM metadata WHERE key='snapshot'"
            ).fetchone()
            if existing is None:
                if resume:
                    raise RunStoreError("RUN_NOT_FOUND", "no_checkpoint_to_resume")
                db.executemany(
                    "INSERT INTO metadata VALUES (?, ?)",
                    (
                        ("snapshot", payload),
                        ("snapshot_sha256", digest),
                        ("status", "running"),
                    ),
                )
            else:
                if not resume:
                    raise RunStoreError("RUN_EXISTS", "use_explicit_resume")
                stored_hash = db.execute(
                    "SELECT value FROM metadata WHERE key='snapshot_sha256'"
                ).fetchone()
                if (
                    existing[0] != payload
                    or stored_hash is None
                    or stored_hash[0] != digest
                ):
                    raise RunStoreError("SNAPSHOT_MISMATCH", "immutable_inputs_changed")
                db.execute(
                    "UPDATE attempts SET status='interrupted', error_code='INTERRUPTED' WHERE status='running'"
                )
                db.execute("UPDATE metadata SET value='running' WHERE key='status'")

    def attempts(self, case_id: str) -> list[dict]:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT attempt_index,status,error_code,started_utc,finished_utc,next_retry_utc FROM attempts WHERE case_id=? ORDER BY attempt_index",
                (case_id,),
            ).fetchall()
        keys = (
            "attempt_index",
            "status",
            "error_code",
            "started_utc",
            "finished_utc",
            "next_retry_utc",
        )
        return [dict(zip(keys, row)) for row in rows]

    def start_attempt(self, case_id: str, index: int) -> None:
        with self._transaction() as db:
            if db.execute(
                "SELECT 1 FROM attempts WHERE case_id=? AND status='completed'",
                (case_id,),
            ).fetchone():
                raise RunStoreError(
                    "RUN_STORE_ERROR", "completed_case_cannot_be_replayed"
                )
            maximum = db.execute(
                "SELECT coalesce(max(attempt_index),0) FROM attempts WHERE case_id=?",
                (case_id,),
            ).fetchone()[0]
            if index != maximum + 1:
                raise RunStoreError("RUN_STORE_ERROR", "attempt_sequence_invalid")
            db.execute(
                "INSERT INTO attempts(case_id,attempt_index,status,started_utc) VALUES (?,?,'running',?)",
                (case_id, index, utc_now()),
            )

    def snapshot(self) -> tuple[dict, str]:
        with self._transaction() as db:
            rows = dict(
                db.execute(
                    "SELECT key,value FROM metadata WHERE key IN ('snapshot','snapshot_sha256')"
                )
            )
        payload = rows.get("snapshot", "")
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if not payload or digest != rows.get("snapshot_sha256"):
            raise RunStoreError("CHECKPOINT_INVALID", "snapshot_missing_or_changed")
        return json.loads(payload), digest

    def write_step(self, case_id: str, index: int, step_id: str, record: dict) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO steps VALUES (?,?,?,?) ON CONFLICT(case_id,attempt_index,step_id) DO UPDATE SET record=excluded.record",
                (case_id, index, step_id, canonical(record).decode()),
            )

    def finish_attempt(
        self,
        case_id: str,
        index: int,
        *,
        status: str,
        error_code: str | None,
        next_retry_utc: str | None = None,
    ) -> None:
        if status not in {"completed", "failed", "interrupted"}:
            raise ValueError("invalid attempt status")
        with self._transaction() as db:
            cursor = db.execute(
                "UPDATE attempts SET status=?,error_code=?,finished_utc=?,next_retry_utc=? WHERE case_id=? AND attempt_index=? AND status='running'",
                (status, error_code, utc_now(), next_retry_utc, case_id, index),
            )
            if cursor.rowcount != 1:
                raise RunStoreError("RUN_STORE_ERROR", "attempt_not_running")

    def set_status(self, status: str) -> None:
        if status not in {"completed", "interrupted", "failed"}:
            raise ValueError("invalid run status")
        with self._transaction() as db:
            db.execute("UPDATE metadata SET value=? WHERE key='status'", (status,))

    def interrupt_attempt(self, case_id: str, index: int) -> None:
        """Cancellation may arrive after a commit; never overwrite its success."""
        with self._transaction() as db:
            db.execute(
                "UPDATE attempts SET status='interrupted',error_code='INTERRUPTED',finished_utc=? WHERE case_id=? AND attempt_index=? AND status='running'",
                (utc_now(), case_id, index),
            )

    def records(self) -> list[dict]:
        return list(self.iter_records())

    def iter_records(
        self,
        *,
        attempt: tuple[str, int] | None = None,
        offset: int = 0,
        limit: int = -1,
    ):
        query = "SELECT case_id,attempt_index,step_id,record FROM steps"
        parameters = ()
        if attempt is not None:
            query += " WHERE case_id=? AND attempt_index=?"
            parameters = attempt
        query += " ORDER BY case_id,attempt_index,rowid LIMIT ? OFFSET ?"
        with self._transaction() as db:
            cursor = db.execute(query, (*parameters, limit, offset))
            while rows := cursor.fetchmany(128):
                for case_id, index, step_id, record in rows:
                    data = json.loads(record)
                    if set(data) & {"case_id", "attempt_index", "step_id"}:
                        raise RunStoreError(
                            "CHECKPOINT_INVALID", "conflicting_record_identity"
                        )
                    yield dict(
                        case_id=case_id, attempt_index=index, step_id=step_id, **data
                    )

    def iter_attempts(self):
        keys = (
            "case_id",
            "attempt_index",
            "status",
            "error_code",
            "started_utc",
            "finished_utc",
            "next_retry_utc",
        )
        with self._transaction() as db:
            cursor = db.execute(
                "SELECT case_id,attempt_index,status,error_code,started_utc,finished_utc,next_retry_utc FROM attempts ORDER BY case_id,attempt_index"
            )
            while rows := cursor.fetchmany(128):
                for row in rows:
                    yield dict(zip(keys, row))

    def status(self) -> str:
        with self._transaction() as db:
            row = db.execute("SELECT value FROM metadata WHERE key='status'").fetchone()
        return row[0] if row else "unknown"

    def save_summary(self, summary: dict, *, status: str | None = None) -> None:
        """Optionally publish a finalized status with the summary in one transaction."""
        if status is not None and status not in {"completed", "failed"}:
            raise ValueError("invalid summary status")
        with self._transaction() as db:
            db.execute(
                "INSERT INTO metadata VALUES ('summary',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (canonical(summary).decode(),),
            )
            if status is not None:
                db.execute("UPDATE metadata SET value=? WHERE key='status'", (status,))

    def saved_summary(self) -> dict | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT value FROM metadata WHERE key='summary'"
            ).fetchone()
        return json.loads(row[0]) if row else None

    def verify_completed_artifacts(self, case_id: str, index: int) -> None:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT record FROM steps WHERE case_id=? AND attempt_index=?",
                (case_id, index),
            ).fetchall()
        if not rows:
            raise RunStoreError("CHECKPOINT_INVALID", "completed_steps_missing")
        for (record,) in rows:
            data = json.loads(record)
            for key in ("input", "output"):
                artifact = data.get(key)
                if not isinstance(artifact, dict) or not artifact.get("complete"):
                    raise RunStoreError(
                        "CHECKPOINT_INVALID", "completed_artifact_missing"
                    )
                relative = PurePosixPath(artifact["storage_ref"])
                if (
                    relative.is_absolute()
                    or len(relative.parts) != 2
                    or relative.parts[0] != "responses"
                    or "\\" in str(relative)
                    or ":" in str(relative)
                ):
                    raise RunStoreError(
                        "CHECKPOINT_INVALID", "invalid_artifact_reference"
                    )
                path = self.root.joinpath(*relative.parts)
                try:
                    if (
                        not path.resolve(strict=True).is_relative_to(self.root)
                        or path.is_symlink()
                    ):
                        raise OSError
                    digest = hashlib.sha256()
                    count = 0
                    with path.open("rb") as source:
                        while chunk := source.read(1024 * 1024):
                            count += len(chunk)
                            digest.update(chunk)
                    if (
                        count != artifact["size_bytes"]
                        or digest.hexdigest() != artifact["sha256"]
                    ):
                        raise OSError
                except OSError:
                    raise RunStoreError(
                        "CHECKPOINT_INVALID", "artifact_missing_or_changed"
                    ) from None

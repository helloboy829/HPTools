"""One local browser-initiated job at a time, backed by the shared runner."""

import asyncio
import logging
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from aiperf.application.local_job import execute_job, read_json, validate_job
from aiperf.errors import AIperfError
from aiperf.persistence.run_store import RunStore, canonical

CONFIG_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    RecursionError,
)
logger = logging.getLogger(__name__)


class LocalJobError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PreparedJob:
    path: Path
    document: dict = field(repr=False)
    facts: dict


class LocalRuns:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        self.jobs = self.workspace / "jobs"
        self.task = None
        self.state = None

    @staticmethod
    def _job_name(name: str) -> bool:
        return (
            5 <= len(name) <= 255
            and name.lower().endswith(".json")
            and not any(char in name for char in "/\\:\x00")
        )

    def _job_path(self, name: str) -> Path:
        if not self._job_name(name):
            raise LocalJobError(404, "JOB_NOT_FOUND", "未找到该配置文件。")
        path = self.jobs / name
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            raise LocalJobError(404, "JOB_NOT_FOUND", "未找到该配置文件。")
        return path

    def catalog(self) -> list[str]:
        if (
            not self.jobs.is_dir()
            or self.jobs.resolve() != self.jobs
            or self.jobs.is_symlink()
        ):
            return []
        names = []
        for path in self.jobs.iterdir():
            if (
                self._job_name(path.name)
                and path.is_file()
                and not path.is_symlink()
                and path.resolve() == path
            ):
                names.append(path.name)
        return sorted(names, key=str.casefold)

    def _action(self, run_id: str, kind: str) -> str | None:
        run_dir = self.workspace / "runs" / run_id
        journal = run_dir / "run.sqlite3"
        for path in (
            run_dir.parent,
            run_dir,
            run_dir / ".owner.lock",
            journal,
            *(
                run_dir / f"run.sqlite3-{suffix}"
                for suffix in ("journal", "wal", "shm")
            ),
        ):
            if path.is_symlink() or path.resolve() != path:
                raise LocalJobError(409, "RUN_PATH_INVALID", "此运行目录不可用。")
        if not journal.exists():
            return "start"
        with RunStore.open_history(run_dir) as store:
            status = store.status()
            if status == "unknown":
                return "start"
            if kind == "effect" and status in {"running", "failed", "interrupted"}:
                snapshot, _ = store.snapshot()
                if snapshot.get("format") == "aiperf-local-effect/1":
                    return "resume"
        return None

    def prepare(self, name: str) -> PreparedJob:
        path = self._job_path(name)
        document = read_json(path)
        _, policy, _, settings = validate_job(document)
        kind = document["test_kind"]
        run_id = document["run_id"]
        facts = {
            "run_id": run_id,
            "test_kind": kind,
            "allowed_origins": policy.allowed_origins,
            "sha256": sha256(canonical(document)).hexdigest(),
            "action": self._action(run_id, kind),
        }
        if kind == "effect":
            facts.update(
                concurrency=settings.get("concurrency", 1),
                max_attempts=settings["retry"].max_attempts,
            )
        else:
            facts.update(
                concurrency=settings.concurrency,
                request_count=settings.request_count,
                duration_seconds=settings.duration_seconds,
                measurement_scope=settings.measurement_scope,
            )
        return PreparedJob(path, document, facts)

    def start(self, job: PreparedJob, digest: str, action: str) -> dict:
        if self.task is not None:
            raise LocalJobError(409, "LOCAL_RUN_BUSY", "已有本机测试在执行。")
        if digest != job.facts["sha256"] or action != job.facts["action"]:
            raise LocalJobError(
                409, "JOB_CHANGED", "配置或运行状态已变化，请刷新配置后重新确认。"
            )
        self.state = {
            "execution_id": uuid4().hex,
            "run_id": job.facts["run_id"],
            "test_kind": job.facts["test_kind"],
            "status": "running",
            "error_code": None,
        }
        self.task = asyncio.create_task(
            execute_job(
                job.path,
                self.workspace,
                resume=action == "resume",
                document=job.document,
            )
        )
        self.task.add_done_callback(self._finished)
        return dict(self.state)

    def _finished(self, task: asyncio.Task) -> None:
        status = "failed"
        error_code = None
        try:
            status = task.result().status
        except asyncio.CancelledError:
            status = "interrupted"
        except AIperfError as exc:
            error_code = exc.code
        except CONFIG_ERRORS:
            error_code = "LOCAL_CONFIG_ERROR"
        except Exception:  # noqa: BLE001 - background failures must release the slot.
            error_code = "LOCAL_EXECUTION_ERROR"
            logger.error("Unexpected local execution failure: %s", error_code)
        self.state = {**self.state, "status": status, "error_code": error_code}
        self.task = None

    def stop(self, execution_id: str) -> dict:
        if self.task is None or self.state["execution_id"] != execution_id:
            raise LocalJobError(
                409, "LOCAL_RUN_NOT_ACTIVE", "这次执行已结束或不再是当前执行。"
            )
        if self.state["status"] == "running" and not self.task.done():
            self.state = {**self.state, "status": "stopping"}
            self.task.cancel()
        return dict(self.state)

    async def close(self) -> None:
        if self.task is not None:
            task = self.task
            self.stop(self.state["execution_id"])
            await asyncio.gather(task, return_exceptions=True)

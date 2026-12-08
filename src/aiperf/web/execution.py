"""One local browser-initiated job at a time, backed by the shared runner."""

import asyncio
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from aiperf.application.local_job import execute_job, read_json, validate_job
from aiperf.application.policies import RetryPolicy
from aiperf.errors import AIperfError
from aiperf.persistence.run_store import RunStore, canonical
from aiperf.workflows.models import identifier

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
        _, policy, _, settings, _, _ = validate_job(document)
        kind = document["test_kind"]
        run_id = document["run_id"]
        facts = {
            "run_id": run_id,
            "name": document.get("name", name),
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
            if document.get("parent_run_id"):
                selected = document.get("case_ids")
                if selected is not None:
                    facts["case_count"] = len(selected)
                else:
                    parent_root = self.workspace / "runs" / document["parent_run_id"]
                    with RunStore.open_history(parent_root) as parent:
                        snapshot, _ = parent.snapshot()
                        facts["case_count"] = sum(
                            not any(
                                attempt["status"] == "completed"
                                for attempt in parent.attempts(case["case_id"])
                            )
                            for case in snapshot["cases"]
                        )
        else:
            facts.update(
                concurrency=settings.concurrency,
                request_count=settings.request_count,
                duration_seconds=settings.duration_seconds,
                measurement_scope=settings.measurement_scope,
            )
        return PreparedJob(path, document, facts)

    def create_effect_rerun(
        self,
        parent_run_id: str,
        case_ids: list[str] | None,
        retry: dict | None = None,
    ) -> str:
        identifier(parent_run_id)
        parent_root = self.workspace / "runs" / parent_run_id
        if not (parent_root / "run.sqlite3").is_file():
            raise ValueError("parent Run is unavailable")
        with RunStore.open_history(parent_root) as parent:
            status = parent.status()
            snapshot, parent_hash = parent.snapshot()
            if status == "running":
                raise ValueError("parent Run must be stopped before rerun")
            if snapshot.get("format") != "aiperf-local-effect/1":
                raise ValueError("only effect Runs can create rerun jobs")
            all_cases = snapshot.get("cases")
            if not isinstance(all_cases, list) or not all_cases:
                raise ValueError("parent effect snapshot has no cases")
            known_ids = {
                item.get("case_id") for item in all_cases if isinstance(item, dict)
            }
            if case_ids is not None:
                if (
                    not isinstance(case_ids, list)
                    or not case_ids
                    or len(case_ids) > 100_000
                    or any(
                        not isinstance(value, str) or not value for value in case_ids
                    )
                    or len(set(case_ids)) != len(case_ids)
                    or not set(case_ids).issubset(known_ids)
                ):
                    raise ValueError(
                        "selected case IDs do not match the parent snapshot"
                    )
                selected_ids = set(case_ids)
            else:
                selected_ids = {
                    case_id
                    for case_id in known_ids
                    if not any(
                        attempt["status"] == "completed"
                        for attempt in parent.attempts(case_id)
                    )
                }
            if not selected_ids:
                raise ValueError(
                    "parent Run has no failed or unfinished cases to rerun"
                )
            transport = snapshot.get("transport", {})
            if transport.get("custom_ca_sha256"):
                raise ValueError(
                    "custom CA reruns require the original CA configuration"
                )
            selected_retry = retry or snapshot.get("retry", {"max_attempts": 1})
            normalized_retry = dict(selected_retry)
            if "retryable_conditions" in normalized_retry:
                normalized_retry["retryable_conditions"] = tuple(
                    normalized_retry["retryable_conditions"]
                )
            policy = RetryPolicy(**normalized_retry)
            # Validate retry settings even if this Run is resumed from its source.
            retry_config = asdict(policy)
            credential_names = transport.get("credential_names", [])
            credential_env = self._credential_env(parent_run_id, credential_names)
            managed_assets = list(transport.get("assets", {}).values())
            child_id = f"rerun-effect-{uuid4().hex}"
            job = {
                "format": "aiperf-local/1",
                "name": f"重跑 · {parent_run_id}",
                "test_kind": "effect",
                "run_id": child_id,
                "dataset": {
                    "snapshot_run_id": parent_run_id,
                    "max_cases": len(all_cases),
                },
                "parent_run_id": parent_run_id,
                "case_ids": sorted(selected_ids) if case_ids is not None else None,
                "workflow": snapshot["workflow"],
                "target": {
                    "allowed_origins": transport["allowed_origins"],
                    "authorization_acknowledged": True,
                    "base_url": transport.get("base_url"),
                },
                "limits": transport["limits"],
                "credential_env": credential_env,
                "managed_assets": managed_assets,
                "effect": {
                    "retry": retry_config,
                    "transaction_timeout_seconds": snapshot[
                        "transaction_timeout_seconds"
                    ],
                    "capture_limit_bytes": snapshot["capture_limit_bytes"],
                    "concurrency": snapshot["concurrency"],
                },
            }
            if "max_capture_bytes" in snapshot:
                job["effect"]["max_capture_bytes"] = snapshot["max_capture_bytes"]
        validate_job(job)
        filename = child_id + ".json"
        self.jobs.mkdir(exist_ok=True)
        if self.jobs.is_symlink() or self.jobs.resolve() != self.jobs:
            raise OSError("invalid job directory")
        with TemporaryDirectory(prefix="effect-rerun-", dir=self.jobs) as temporary:
            staged = Path(temporary) / filename
            staged.write_text(
                json.dumps(job, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(staged, self.jobs / filename)
        return filename

    def _credential_env(
        self, run_id: str, credential_names: list[str]
    ) -> dict[str, str]:
        matches = []
        if self.jobs.is_dir() and not self.jobs.is_symlink():
            for path in self.jobs.iterdir():
                if (
                    path.suffix.lower() != ".json"
                    or path.is_symlink()
                    or not path.is_file()
                    or path.resolve() != path
                ):
                    continue
                try:
                    document = read_json(path)
                except (OSError, ValueError, TypeError):
                    continue
                if document.get("run_id") == run_id:
                    matches.append(document.get("credential_env", {}))
        if len(matches) > 1:
            raise ValueError("parent Run credential mapping is ambiguous")
        if matches:
            mapping = matches[0]
            if not isinstance(mapping, dict) or set(mapping) != set(credential_names):
                raise ValueError("parent Run credential mapping no longer matches")
            return mapping
        return {name: f"AIPERF_SECRET_{name}" for name in credential_names}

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
                parent_run_id=(
                    job.document.get("parent_run_id") if action == "start" else None
                ),
                case_ids=(
                    tuple(job.document["case_ids"])
                    if action == "start" and job.document.get("case_ids") is not None
                    else None
                ),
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

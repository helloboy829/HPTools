"""Catalog CLI Run journals without exposing snapshots or artifact paths."""

from heapq import nsmallest
from pathlib import Path

from aiperf.persistence.run_store import RunStore, RunStoreError
from aiperf.reporting import summarize
from aiperf.workflows.models import identifier

STATUSES = {"running", "completed", "interrupted", "failed"}
EFFECT_FIELDS = (
    "case_count",
    "completed_cases",
    "failed_cases",
    "interrupted_cases",
    "not_started_cases",
    "total_attempts",
    "retry_attempts",
    "recorded_artifact_bytes",
)
PERFORMANCE_FIELDS = (
    "scheduled_count",
    "completed_count",
    "success_count",
    "failed_count",
    "cancelled_count",
    "uncertain_attempts",
    "preparation_http_requests",
    "preparation_seconds",
    "elapsed_seconds",
    "transactions_per_second",
)


class History:
    def __init__(self, workspace: Path) -> None:
        if not workspace.is_absolute():
            raise ValueError("workspace must be an absolute path")
        self.runs = workspace.resolve() / "runs"

    def _run_dir(self, run_id: str) -> Path:
        identifier(run_id)
        root = self.runs / run_id
        journal = root / "run.sqlite3"
        # Also reject Windows junctions and redirected SQLite sidecars.
        if (
            not journal.is_file()
            or journal.resolve(strict=True) != journal
            or journal.is_symlink()
            or root.is_symlink()
            or self.runs.is_symlink()
            or any(
                path.is_symlink() or path.resolve() != path
                for path in (
                    root / "run.sqlite3-journal",
                    root / "run.sqlite3-wal",
                    root / "run.sqlite3-shm",
                )
            )
        ):
            raise FileNotFoundError
        return root

    def _ids(self, after: str | None):
        if not self.runs.is_dir() or self.runs.resolve() != self.runs:
            return
        for child in self.runs.iterdir():
            if after is not None and child.name <= after:
                continue
            try:
                self._run_dir(child.name)
            except (ValueError, OSError, RuntimeError):
                continue
            yield child.name

    def page(self, limit: int, after: str | None) -> dict:
        if after is not None:
            identifier(after)
        names = nsmallest(limit + 1, self._ids(after))
        items = []
        for name in names[:limit]:
            try:
                with RunStore.open_history(self._run_dir(name)) as store:
                    status = store.status()
            except (RunStoreError, OSError, RuntimeError):
                status = "unavailable"
            items.append(
                {
                    "run_id": name,
                    "status": status if status in STATUSES else "unavailable",
                }
            )
        return {
            "items": items,
            "next_cursor": names[limit - 1] if len(names) > limit else None,
        }

    def report(self, run_id: str) -> dict:
        with RunStore.open_history(self._run_dir(run_id)) as store:
            status = store.status()
            if status == "running":
                raise RunStoreError("RUN_NOT_FINALIZED", "status_is_running")
            if status not in STATUSES:
                raise RunStoreError("CHECKPOINT_INVALID", "unknown_run_status")
            summary = summarize(store)
        if summary["run_id"] != run_id:
            raise RunStoreError("CHECKPOINT_INVALID", "run_identity_mismatch")
        result = {
            "run_id": run_id,
            "status": status,
            "test_kind": summary["test_kind"],
            "snapshot_sha256": summary["snapshot_sha256"],
            "http_requests": summary["http_requests"],
        }
        if summary["test_kind"] == "effect":
            return {
                **result,
                **{key: summary[key] for key in EFFECT_FIELDS},
                "evaluation_status": "NOT_EVALUATED",
                "artifact_integrity": "not_checked",
            }
        scope = summary["measurement_scope"]
        if scope not in {"end_to_end", "call_only"}:
            raise RunStoreError("CHECKPOINT_INVALID", "unknown_measurement_scope")
        return {
            **result,
            **{key: summary[key] for key in PERFORMANCE_FIELDS},
            "measurement_scope": scope,
            "latency_ms": summary["latency_ms"],
            "throughput_unavailable_reason": summary["throughput_unavailable_reason"],
            "ttft_ms": summary["ttft_ms"],
            "ttft_sample_count": summary["ttft_sample_count"],
            "ttft_coverage": summary["ttft_coverage"],
            "ttft_unavailable_reason": summary["ttft_unavailable_reason"],
            "generation_observation_count": summary["generation_observation_count"],
            "token_timing": summary["token_timing"],
            "output_tokens": summary["output_tokens"],
            "cv_metrics": summary["cv_metrics"],
        }

    def event_snapshot(self, run_id: str) -> dict:
        """Return a safe, lightweight projection for the run event stream."""
        with RunStore.open_history(self._run_dir(run_id)) as store:
            status = store.status()
            summary = summarize(store)

        if summary["run_id"] != run_id:
            raise RunStoreError("CHECKPOINT_INVALID", "run_identity_mismatch")

        if summary["test_kind"] == "effect":
            completed = summary["completed_cases"] + summary["failed_cases"]
            data = {
                "test_kind": "effect",
                "scheduled": summary["case_count"] - summary["not_started_cases"],
                "completed": completed,
                "success": summary["completed_cases"],
                "failed": summary["failed_cases"],
                "in_flight": 0,
                "case_count": summary["case_count"],
                "completed_cases": summary["completed_cases"],
                "failed_cases": summary["failed_cases"],
                "interrupted_cases": summary["interrupted_cases"],
                "not_started_cases": summary["not_started_cases"],
                "total_attempts": summary["total_attempts"],
                "http_requests": summary["http_requests"],
            }
        else:
            scheduled = summary["scheduled_count"]
            completed = summary["completed_count"]
            data = {
                "test_kind": "performance",
                "scheduled": scheduled,
                "completed": completed,
                "success": summary["success_count"],
                "failed": summary["failed_count"],
                "in_flight": max(0, scheduled - completed - summary["cancelled_count"]),
                "scheduled_count": scheduled,
                "completed_count": completed,
                "success_count": summary["success_count"],
                "failed_count": summary["failed_count"],
                "cancelled_count": summary["cancelled_count"],
                "http_requests": summary["http_requests"],
            }
        return {"run_id": run_id, "status": status, "data": data}

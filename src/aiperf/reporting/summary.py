"""Rebuild reports from durable facts; business response files are never read."""

from collections import Counter
from math import ceil, isfinite
import sqlite3

from aiperf.persistence.run_store import RunStore, RunStoreError


def effect_records(store: RunStore, snapshot: dict):
    for case in snapshot["cases"]:
        yield effect_case_record(
            snapshot["run_id"], case, store.attempts(case["case_id"])
        )


def effect_case_record(run_id: str, case: dict, history: list[dict]) -> dict:
    completed = next((a for a in history if a["status"] == "completed"), None)
    status = (
        "completed"
        if completed
        else "not_started"
        if not history
        else "interrupted"
        if history[-1]["status"] in {"running", "interrupted"}
        else "failed"
    )
    return {
        "run_id": run_id,
        "case_id": case["case_id"],
        "ordinal": case["ordinal"],
        "status": status,
        "selected_attempt_index": completed["attempt_index"] if completed else None,
        "attempt_count": len(history),
        "error_code": None
        if completed or not history
        else "INTERRUPTED"
        if history[-1]["status"] == "running"
        else history[-1]["error_code"],
        "evaluation_status": "NOT_EVALUATED",
    }


def summarize(store: RunStore) -> dict:
    snapshot, digest = store.snapshot()
    format = snapshot.get("format")
    status = store.status()
    result = {
        "run_id": snapshot["run_id"],
        "snapshot_sha256": digest,
        "stored_status": status,
        "status": "interrupted" if status == "running" else status,
    }
    if format == "aiperf-local-effect/1":
        counts = Counter()
        attempts = retries = 0
        for record in effect_records(store, snapshot):
            counts[record["status"]] += 1
            attempts += record["attempt_count"]
            retries += max(0, record["attempt_count"] - 1)
        step_counts = Counter()
        http = 0
        artifact_bytes = 0
        seen = set()
        for step in store.iter_records():
            step_counts[
                "interrupted" if step["status"] == "running" else step["status"]
            ] += 1
            http += bool(step.get("network_attempted"))
            for field in ("input", "output"):
                artifact = step.get(field)
                if artifact and artifact["storage_ref"] not in seen:
                    seen.add(artifact["storage_ref"])
                    artifact_bytes += artifact["size_bytes"]
        result.update(
            test_kind="effect",
            artifact_integrity="not_checked",
            case_count=len(snapshot["cases"]),
            completed_cases=counts["completed"],
            failed_cases=counts["failed"],
            interrupted_cases=counts["interrupted"],
            not_started_cases=counts["not_started"],
            total_attempts=attempts,
            retry_attempts=retries,
            http_requests=http,
            step_counts=dict(step_counts),
            recorded_artifact_bytes=artifact_bytes,
            evaluation_status="NOT_EVALUATED",
            lineage=snapshot.get("lineage"),
        )
        return result
    if format != "aiperf-local-performance/1":
        raise RunStoreError("CHECKPOINT_INVALID", "unsupported_run_format")
    # SQLite's temporary database spills to disk, so a long Run's exact samples
    # and distinct case IDs do not become an unbounded Python list or set.
    try:
        db = sqlite3.connect("")
    except sqlite3.Error:
        raise RunStoreError(
            "REPORT_FAILED", "report_scratch_database_unavailable"
        ) from None
    counts = Counter()
    errors = Counter()
    statuses = Counter()
    preparation_errors = Counter()
    preparation_cases = 0
    preparation_http = http = received = 0
    try:
        db.execute("CREATE TABLE samples (case_id TEXT, duration REAL)")
        for record in store.iter_records():
            if record.get("phase") == "preparation":
                preparation_cases += 1
                if record.get("error_code"):
                    preparation_errors[record["error_code"]] += 1
                preparation_http += sum(
                    bool(s.get("network_attempted", s.get("http_status") is not None))
                    for s in record["steps"]
                )
                continue
            counts["scheduled"] += 1
            cancelled = record.get("error_code") == "CANCELLED"
            counts["cancelled" if cancelled else "completed"] += 1
            counts["success" if record.get("success") else "failed"] += not cancelled
            if record.get("error_code"):
                errors[record["error_code"]] += 1
            duration = record.get("duration_ms")
            if (
                not cancelled
                and type(duration) in (int, float)
                and isfinite(duration)
                and duration >= 0
            ):
                db.execute(
                    "INSERT INTO samples VALUES (?,?)",
                    (record.get("source_case_id"), duration),
                )
            for step in record.get("steps", []):
                http += bool(
                    step.get("network_attempted", step.get("http_status") is not None)
                )
                received += step.get("received_bytes", 0)
                if step.get("http_status") is not None:
                    statuses[str(step["http_status"])] += 1
        # Intent committed before a crash may not have a terminal record.
        all_attempts = 0
        uncertain = 0
        for attempt in store.iter_attempts():
            if attempt["case_id"].startswith("request-"):
                all_attempts += 1
                uncertain += attempt["status"] in {"running", "interrupted"}
        db.execute("CREATE INDEX durations ON samples(duration)")
        n, minimum, maximum, mean = db.execute(
            "SELECT count(*),min(duration),max(duration),avg(duration) FROM samples"
        ).fetchone()
        percentiles = {
            f"p{percent}": db.execute(
                "SELECT duration FROM samples ORDER BY duration LIMIT 1 OFFSET ?",
                (ceil(percent / 100 * n) - 1,),
            ).fetchone()[0]
            if n
            else None
            for percent in (50, 90, 95, 99)
        }
        saved = store.saved_summary() or {}
        preparation_seconds = saved.get("preparation_seconds")
        if (
            type(preparation_seconds) not in (int, float)
            or not isfinite(preparation_seconds)
            or preparation_seconds < 0
        ):
            preparation_seconds = None
        elapsed = saved.get("elapsed_seconds")
        if (
            type(elapsed) not in (int, float)
            or not isfinite(elapsed)
            or elapsed <= 0
            or saved.get("scheduled_count") != all_attempts
        ):
            elapsed = None
        result.update(
            test_kind="performance",
            measurement_scope=snapshot["config"]["measurement_scope"],
            scheduled_count=all_attempts,
            recorded_count=counts["scheduled"],
            completed_count=counts["completed"],
            success_count=counts["success"],
            failed_count=counts["failed"],
            cancelled_count=counts["cancelled"],
            uncertain_attempts=uncertain,
            http_requests=http,
            preparation_http_requests=preparation_http,
            preparation_recorded_cases=preparation_cases,
            preparation_error_counts=dict(preparation_errors),
            preparation_seconds=preparation_seconds,
            stop_reason=saved.get("stop_reason"),
            received_bytes=received,
            http_status_counts=dict(statuses),
            error_counts=dict(errors),
            latency_ms={
                "sample_count": n,
                "filter": "completed_including_failures_excluding_cancelled",
                "algorithm": "nearest-rank",
                "min": minimum,
                "max": maximum,
                "mean": mean,
                **percentiles,
            },
            elapsed_seconds=elapsed,
            transactions_per_second=counts["completed"] / elapsed if elapsed else None,
            success_transactions_per_second=counts["success"] / elapsed
            if elapsed
            else None,
            throughput_unavailable_reason=None
            if elapsed
            else "continuous_timing_not_persisted",
            ttft_ms=None,
            ttft_unavailable_reason="protocol_adapter_not_configured",
        )
        return result
    except sqlite3.Error:
        raise RunStoreError("REPORT_FAILED", "report_scratch_database_failed") from None
    finally:
        db.close()

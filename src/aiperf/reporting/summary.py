"""Rebuild reports from durable facts; business response files are never read."""

import sqlite3
from collections import Counter
from math import ceil, isfinite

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


def _cv_report(
    profiles: object,
    samples: dict[str, dict],
    *,
    scheduled: int,
    elapsed_seconds: float | None,
) -> dict:
    if not isinstance(profiles, dict):
        raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_profile_snapshot")
    result = {}
    for step_id, profile in profiles.items():
        if not isinstance(step_id, str) or not isinstance(profile, dict):
            raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_profile_snapshot")
        data = samples.get(step_id, {})

        def metric(field: str, current: dict = data) -> dict:
            count = current.get(f"{field}_count", 0)
            return {
                "total": current.get(f"{field}_total", 0) if count else None,
                "coverage": count / scheduled if scheduled else 0.0,
                "observations": count,
            }

        response_count = data.get("response_bytes_count", 0)
        complete_count = data.get("response_complete_count", 0)
        incomplete_count = data.get("response_incomplete_count", 0)
        images = metric("images")
        frames = metric("frames")
        elapsed = elapsed_seconds if elapsed_seconds and elapsed_seconds > 0 else None
        image_work = data.get("image_elapsed_work", 0)
        frame_work = data.get("frame_elapsed_work", 0)
        result[step_id] = {
            "profile": profile,
            "observation_count": data.get("attempted_observations", 0),
            "not_attempted_observations": data.get("not_attempted_observations", 0),
            "observation_coverage": (
                data.get("attempted_observations", 0) / scheduled if scheduled else 0.0
            ),
            "completed_steps": data.get("completed_steps", 0),
            "failed_steps": data.get("failed_steps", 0),
            "interrupted_steps": data.get("interrupted_steps", 0),
            "skipped_steps": data.get("skipped_steps", 0),
            "unrecorded_steps": data.get("unrecorded_steps", 0),
            "images": images,
            "frames": frames,
            "pixels": metric("pixels"),
            "dimensions": {
                "width_min": data.get("width_min"),
                "width_max": data.get("width_max"),
                "width_coverage": data.get("width_count", 0) / scheduled
                if scheduled
                else 0.0,
                "height_min": data.get("height_min"),
                "height_max": data.get("height_max"),
                "height_coverage": data.get("height_count", 0) / scheduled
                if scheduled
                else 0.0,
            },
            "input_bytes": metric("input_bytes"),
            "response_bytes": {
                "total": data.get("response_bytes_total", 0)
                if response_count
                else None,
                "coverage": response_count / scheduled if scheduled else 0.0,
                "completeness_coverage": (
                    (complete_count + incomplete_count) / scheduled
                    if scheduled
                    else 0.0
                ),
                "observations": response_count,
                "complete_observations": complete_count,
                "incomplete_observations": incomplete_count,
                "all_complete": False
                if incomplete_count > 0
                else True
                if complete_count == scheduled and scheduled > 0
                else None,
            },
            "requests_per_second": (
                data.get("attempted_observations", 0) / elapsed if elapsed else None
            ),
            "images_per_second": images["total"] / elapsed
            if images["total"] is not None and elapsed
            else None,
            "frames_per_second": frames["total"] / elapsed
            if frames["total"] is not None and elapsed
            else None,
            "observed_step_latency_ms": data.get("step_elapsed_total_ms", 0)
            / data.get("step_elapsed_count", 1)
            if data.get("step_elapsed_count", 0)
            else None,
            "amortized_ms_per_image": data.get("image_elapsed_total_ms", 0) / image_work
            if image_work > 0
            else None,
            "amortized_ms_per_frame": data.get("frame_elapsed_total_ms", 0) / frame_work
            if frame_work > 0
            else None,
            "latency_basis": "matched_cv_step_elapsed_over_explicit_workload_count",
            "visual_tokens": {
                "count": None,
                "source": "unavailable",
                "reason": "visual_preprocessor_not_configured",
            },
        }
    return result


def _accumulate_cv_step_status(
    samples: dict[str, dict], step_id: str, *, status: str | None, unrecorded: bool
) -> None:
    target = samples.setdefault(
        step_id,
        {
            "attempted_observations": 0,
            "not_attempted_observations": 0,
            "completed_steps": 0,
            "failed_steps": 0,
            "interrupted_steps": 0,
            "skipped_steps": 0,
            "unrecorded_steps": 0,
        },
    )
    if status == "completed":
        target["completed_steps"] += 1
    elif status == "failed":
        target["failed_steps"] += 1
    elif status == "interrupted":
        target["interrupted_steps"] += 1
    elif status == "skipped":
        target["skipped_steps"] += 1
    if unrecorded:
        target["unrecorded_steps"] += 1
    target["not_attempted_observations"] += 1


def _accumulate_cv_sample(
    samples: dict[str, dict],
    step_id: str,
    value: object,
    *,
    network_attempted: bool,
    status: str | None,
) -> None:
    if not isinstance(value, dict):
        raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_step_record")
    fields = ("images", "frames", "pixels", "input_bytes", "response_bytes")
    target = samples.setdefault(
        step_id,
        {
            "attempted_observations": 0,
            "not_attempted_observations": 0,
            "completed_steps": 0,
            "failed_steps": 0,
            "interrupted_steps": 0,
            "skipped_steps": 0,
            "unrecorded_steps": 0,
            **{
                f"{field}_{suffix}": 0
                for field in fields
                for suffix in ("total", "count")
            },
            "response_complete_count": 0,
            "response_incomplete_count": 0,
            "step_elapsed_total_ms": 0.0,
            "step_elapsed_count": 0,
            "image_elapsed_total_ms": 0.0,
            "image_elapsed_work": 0,
            "frame_elapsed_total_ms": 0.0,
            "frame_elapsed_work": 0,
            "width_count": 0,
            "width_min": None,
            "width_max": None,
            "height_count": 0,
            "height_min": None,
            "height_max": None,
        },
    )
    if status == "completed":
        target["completed_steps"] += 1
    elif status == "failed":
        target["failed_steps"] += 1
    elif status == "interrupted":
        target["interrupted_steps"] += 1
    elif status == "skipped":
        target["skipped_steps"] += 1
    if network_attempted:
        target["attempted_observations"] += 1
    else:
        target["not_attempted_observations"] += 1
        return
    for field in fields:
        number = value.get(field)
        if number is None:
            continue
        if type(number) is not int or number < 0:
            raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_count_fact")
        target[f"{field}_total"] += number
        target[f"{field}_count"] += 1
    for field in ("width", "height"):
        dimension = value.get(field)
        if dimension is None:
            continue
        if type(dimension) is not int or dimension < 0:
            raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_dimension")
        target[f"{field}_count"] += 1
        target[f"{field}_min"] = (
            dimension
            if target[f"{field}_min"] is None
            else min(target[f"{field}_min"], dimension)
        )
        target[f"{field}_max"] = (
            dimension
            if target[f"{field}_max"] is None
            else max(target[f"{field}_max"], dimension)
        )
    complete = value.get("response_complete")
    if complete is not None and type(complete) is not bool:
        raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_response_complete")
    if complete is True:
        target["response_complete_count"] += 1
    elif complete is False:
        target["response_incomplete_count"] += 1
    elapsed = value.get("elapsed_ms")
    if elapsed is not None:
        if type(elapsed) not in (int, float) or not isfinite(elapsed) or elapsed < 0:
            raise RunStoreError("CHECKPOINT_INVALID", "invalid_cv_step_latency")
        target["step_elapsed_total_ms"] += elapsed
        target["step_elapsed_count"] += 1
        for field, prefix in (("images", "image"), ("frames", "frame")):
            work = value.get(field)
            if type(work) is int and work > 0:
                target[f"{prefix}_elapsed_total_ms"] += elapsed
                target[f"{prefix}_elapsed_work"] += work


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
    generation_observations = ttft_samples = 0
    ttft_total_ms = 0.0
    estimated_tpot_total_ms = measured_itl_total_ms = 0.0
    estimated_tpot_samples = measured_itl_samples = 0
    output_token_source_counts = Counter()
    output_token_count_total = 0
    output_token_estimate_low = output_token_estimate_high = 0
    output_token_estimate_range_samples = 0
    generation_duration_total_ms = 0.0
    cv_samples: dict[str, dict] = {}
    token_rate_observations = 0
    token_rate_count_total = 0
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
            for step_index, step in enumerate(record.get("steps", [])):
                cv_metrics = step.get("cv_metrics")
                if cv_metrics is not None:
                    step_id = step.get("step_id")
                    if not isinstance(step_id, str):
                        raise RunStoreError(
                            "CHECKPOINT_INVALID", "cv_step_identity_missing"
                        )
                    _accumulate_cv_sample(
                        cv_samples,
                        step_id,
                        cv_metrics,
                        network_attempted=step.get("network_attempted") is True,
                        status=step.get("status"),
                    )
                elif isinstance(step.get("step_id"), str) and step[
                    "step_id"
                ] in snapshot.get("cv_profiles", {}):
                    _accumulate_cv_step_status(
                        cv_samples,
                        step["step_id"],
                        status=step.get("status"),
                        unrecorded=False,
                    )
                generation = step.get("generation")
                if isinstance(generation, dict):
                    generation_observations += 1
                    ttft = generation.get("ttft_ms")
                    if type(ttft) in (int, float) and isfinite(ttft) and ttft >= 0:
                        ttft_samples += 1
                        ttft_total_ms += ttft
                    tpot = generation.get("estimated_tpot_ms")
                    if type(tpot) in (int, float) and isfinite(tpot) and tpot >= 0:
                        estimated_tpot_samples += 1
                        estimated_tpot_total_ms += tpot
                    measured_intervals = generation.get("measured_token_intervals_ms")
                    if isinstance(measured_intervals, list):
                        for interval in measured_intervals:
                            if (
                                type(interval) in (int, float)
                                and isfinite(interval)
                                and interval >= 0
                            ):
                                measured_itl_samples += 1
                                measured_itl_total_ms += interval
                    generation_duration = generation.get("generation_duration_ms")
                    if (
                        type(generation_duration) in (int, float)
                        and isfinite(generation_duration)
                        and generation_duration > 0
                    ):
                        generation_duration_total_ms += generation_duration
                        token_rate_observations += 1
                        generation_tokens = generation.get("output_tokens")
                        if isinstance(generation_tokens, dict):
                            rate_count = generation_tokens.get("token_count")
                            if type(rate_count) is int and rate_count >= 0:
                                token_rate_count_total += rate_count
                    output_tokens = generation.get("output_tokens")
                    if isinstance(output_tokens, dict):
                        token_count = output_tokens.get("token_count")
                        source = output_tokens.get("source")
                        if (
                            type(token_count) is int
                            and token_count >= 0
                            and isinstance(source, str)
                            and source
                        ):
                            output_token_source_counts[source] += 1
                            output_token_count_total += token_count
                            low = output_tokens.get("low_tokens")
                            high = output_tokens.get("high_tokens")
                            if (
                                type(low) is int
                                and type(high) is int
                                and 0 <= low <= token_count <= high
                            ):
                                pass
                            elif output_tokens.get("exact") is True:
                                low = high = token_count
                            else:
                                low = high = None
                            if low is not None:
                                output_token_estimate_low += low
                                output_token_estimate_high += high
                                output_token_estimate_range_samples += 1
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
        for step_id in snapshot.get("cv_profiles", {}):
            target = cv_samples.setdefault(
                step_id,
                {"attempted_observations": 0, "not_attempted_observations": 0},
            )
            classified = target.get("attempted_observations", 0) + target.get(
                "not_attempted_observations", 0
            )
            unrecorded = max(0, all_attempts - classified)
            if unrecorded:
                target["not_attempted_observations"] += unrecorded
                target["unrecorded_steps"] = (
                    target.get("unrecorded_steps", 0) + unrecorded
                )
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
            ttft_ms=(ttft_total_ms / ttft_samples) if ttft_samples else None,
            ttft_sample_count=ttft_samples,
            ttft_coverage=(ttft_samples / generation_observations)
            if generation_observations
            else 0.0,
            ttft_unavailable_reason=(
                None
                if ttft_samples == generation_observations and ttft_samples > 0
                else "protocol_adapter_not_configured"
                if generation_observations == 0
                else "generation_content_timing_incomplete"
            ),
            generation_observation_count=generation_observations,
            token_timing={
                "estimated_tpot_sample_count": estimated_tpot_samples,
                "estimated_tpot_mean_ms": (
                    estimated_tpot_total_ms / estimated_tpot_samples
                    if estimated_tpot_samples
                    else None
                ),
                "measured_itl_sample_count": measured_itl_samples,
                "measured_itl_mean_ms": (
                    measured_itl_total_ms / measured_itl_samples
                    if measured_itl_samples
                    else None
                ),
            },
            cv_metrics=_cv_report(
                snapshot.get("cv_profiles", {}),
                cv_samples,
                scheduled=all_attempts,
                elapsed_seconds=elapsed,
            ),
            output_tokens={
                "counted_observations": sum(output_token_source_counts.values()),
                "source_counts": dict(output_token_source_counts),
                "reported_count_sum": output_token_count_total,
                "generation_token_per_second": (
                    token_rate_count_total / (generation_duration_total_ms / 1000)
                    if generation_duration_total_ms > 0 and token_rate_observations > 0
                    else None
                ),
                "generation_token_rate_observations": token_rate_observations,
                "estimate_range_sum": {
                    "samples": output_token_estimate_range_samples,
                    "low": output_token_estimate_low,
                    "high": output_token_estimate_high,
                },
            },
        )
        return result
    except sqlite3.Error:
        raise RunStoreError("REPORT_FAILED", "report_scratch_database_failed") from None
    finally:
        db.close()

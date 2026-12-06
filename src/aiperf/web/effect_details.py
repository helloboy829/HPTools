"""Read verified effect bodies from a committed Run snapshot."""

import codecs
from contextlib import contextmanager
from dataclasses import dataclass

from aiperf.packages import PackageError
from aiperf.packages.capture import artifact_source
from aiperf.persistence.run_store import RunStore, RunStoreError
from aiperf.reporting.summary import effect_case_record

PREVIEW_BYTES = 8 * 1024
PREVIEW_VERIFY_BYTES = 64 * 1024 * 1024
STEP_FIELDS = (
    "step_id",
    "status",
    "http_status",
    "error_code",
    "elapsed_ms",
    "received_bytes",
    "response_complete",
    "network_attempted",
)


@dataclass
class BodyBudget:
    remaining: int

    def reserve(self, size: int) -> None:
        if size > self.remaining:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "effect_export_body_limit")
        self.remaining -= size


def read_body(root, artifact, *, preview: bool, budget: BodyBudget | None = None):
    if artifact is None:
        return {"state": "not_recorded"}, None
    if not isinstance(artifact, dict) or type(artifact.get("size_bytes")) is not int:
        return {"state": "unavailable"}, None
    size = artifact["size_bytes"]
    source_size = artifact.get("source_bytes")
    if type(source_size) is not int or source_size < 0 or size < 0:
        return {"state": "unavailable"}, None
    info = {"size_bytes": size, "source_bytes": source_size}
    if preview and budget is None and size > PREVIEW_VERIFY_BYTES:
        return dict(info, state="too_large"), None
    if budget is not None:
        budget.reserve(max(size, 0))
    try:
        with artifact_source(root, artifact) as source:
            data = source.read(min(size, PREVIEW_BYTES) if preview else size)
    except (PackageError, OSError, RuntimeError):
        return dict(info, state="unavailable"), None
    info.update(
        state="complete" if artifact["complete"] else "incomplete",
        sha256=artifact["sha256"],
        preview_truncated=preview and size > PREVIEW_BYTES,
    )
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        text = decoder.decode(data, final=not info["preview_truncated"])
        if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
            return dict(info, encoding="binary"), data
    except UnicodeDecodeError:
        return dict(info, encoding="binary"), data
    return dict(info, encoding="utf-8", text=text), None


@contextmanager
def open_effect(history, run_id):
    with RunStore.open_history(history._run_dir(run_id)) as store:
        status = store.status()
        if status == "running":
            raise RunStoreError("RUN_NOT_FINALIZED", "status_is_running")
        if status not in {"completed", "interrupted", "failed"}:
            raise RunStoreError("CHECKPOINT_INVALID", "unknown_run_status")
        snapshot, digest = store.snapshot()
        if snapshot["run_id"] != run_id:
            raise RunStoreError("CHECKPOINT_INVALID", "run_identity_mismatch")
        if snapshot.get("format") != "aiperf-local-effect/1":
            raise RunStoreError("EFFECT_RUN_REQUIRED", "only_effect_has_details")
        yield (
            store,
            snapshot,
            {"run_id": run_id, "status": status, "snapshot_sha256": digest},
        )


def case_page(history, run_id: str, offset: int, limit: int) -> dict:
    with open_effect(history, run_id) as (store, snapshot, _):
        cases = snapshot["cases"]
        return {
            "items": [
                effect_case_record(run_id, case, store.attempts(case["case_id"]))
                for case in cases[offset : offset + limit]
            ],
            "total": len(cases),
        }


def case_detail(
    history, run_id: str, case_id: str, attempt: int | None, offset: int
) -> dict:
    with open_effect(history, run_id) as (store, snapshot, _):
        case = next(
            (row for row in snapshot["cases"] if row["case_id"] == case_id), None
        )
        if case is None:
            raise RunStoreError("CASE_NOT_FOUND", "unknown_case")
        attempts = store.attempts(case_id)
        record = effect_case_record(run_id, case, attempts)
        if attempt is None and attempts:
            attempt = record["selected_attempt_index"] or attempts[-1]["attempt_index"]
        if attempt is not None and not any(
            row["attempt_index"] == attempt for row in attempts
        ):
            raise RunStoreError("ATTEMPT_NOT_FOUND", "unknown_attempt")
        steps = (
            list(store.iter_records(attempt=(case_id, attempt), offset=offset, limit=2))
            if attempt
            else []
        )
        step = None
        if steps:
            first = steps[0]
            step = {key: first.get(key) for key in STEP_FIELDS}
            for side in ("input", "output"):
                step[side], _ = read_body(store.root, first.get(side), preview=True)
        return {
            "case": record,
            "attempts": attempts,
            "attempt_index": attempt,
            "step": step,
            "has_more_steps": len(steps) > 1,
        }

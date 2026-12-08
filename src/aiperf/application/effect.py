"""Bounded effect attempts, durable checkpoints and explicit resume."""

import asyncio
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from aiperf.application.http_workflow import HttpWorkflowAttempt
from aiperf.application.policies import RetryPolicy
from aiperf.application.serialization import case_document, workflow_document
from aiperf.datasets.models import DatasetCase
from aiperf.persistence.budget import CaptureBudget
from aiperf.persistence.capture import _disk_call
from aiperf.persistence.run_store import RunStore, RunStoreError, canonical
from aiperf.protocols import GenerationProfile
from aiperf.transport import AiohttpTransport
from aiperf.workflows import TransactionIdentity, WorkflowRunner, WorkflowSpec
from aiperf.workflows.models import identifier, positive_number


@dataclass(frozen=True, slots=True)
class EffectSummary:
    run_id: str
    case_count: int
    completed_cases: int
    failed_cases: int
    blocked_cases: int
    total_attempts: int
    evaluation_status: str = "NOT_EVALUATED"

    @property
    def status(self) -> str:
        return "completed" if self.completed_cases == self.case_count else "failed"


class EffectCoordinator:
    def __init__(
        self,
        spec: WorkflowSpec,
        transport: AiohttpTransport,
        store: RunStore,
        *,
        retry: RetryPolicy,
        transaction_timeout_seconds: float,
        capture_limit_bytes: int,
        concurrency: int = 1,
        secret_literals: tuple[bytes, ...] = (),
        max_capture_bytes: int | None = None,
        stream_profiles: dict[str, GenerationProfile] | None = None,
    ) -> None:
        if not isinstance(retry, RetryPolicy):
            raise TypeError("retry must be a RetryPolicy")
        positive_number(transaction_timeout_seconds)
        if type(concurrency) is not int or not 1 <= concurrency <= 100:
            raise ValueError("concurrency must be in 1..100")
        if type(capture_limit_bytes) is not int or capture_limit_bytes < 1:
            raise ValueError("capture limit must be a positive integer")
        self.spec = deepcopy(spec)
        self.stream_profiles = dict(stream_profiles or {})
        self.transport = transport
        self.store = store
        self.retry = retry
        self.timeout = transaction_timeout_seconds
        self.capture_limit = capture_limit_bytes
        self.concurrency = concurrency
        self.secrets = tuple(
            set(secret_literals) | set(transport.capture_secret_literals())
        )
        if max_capture_bytes is not None and (
            type(max_capture_bytes) is not int or max_capture_bytes < 1
        ):
            raise ValueError("max_capture_bytes must be a positive integer")
        self.max_capture_bytes = max_capture_bytes
        self.capture_budget = None
        self._quota_exhausted = asyncio.Event()

    async def run(
        self,
        run_id: str,
        cases: tuple[DatasetCase, ...],
        *,
        resume: bool = False,
        lineage: dict | None = None,
    ) -> EffectSummary:
        identifier(run_id)
        if (
            type(resume) is not bool
            or not isinstance(cases, tuple)
            or not cases
            or any(not isinstance(c, DatasetCase) for c in cases)
            or len({c.case_id for c in cases}) != len(cases)
        ):
            raise ValueError("cases must be a nonempty tuple with distinct case IDs")
        cases = deepcopy(cases)
        if resume and lineage is None:
            previous, _ = await _disk_call(self.store.snapshot)
            lineage = previous.get("lineage")
        snapshot = {
            "format": "aiperf-local-effect/1",
            "run_id": run_id,
            "workflow": workflow_document(self.spec),
            "streaming_profiles": {
                key: asdict(value) for key, value in self.stream_profiles.items()
            },
            "cases": [case_document(c) for c in cases],
            "retry": asdict(self.retry),
            "transaction_timeout_seconds": self.timeout,
            "capture_limit_bytes": self.capture_limit,
            "concurrency": self.concurrency,
            "transport": self.transport.configuration_facts(),
            "lineage": lineage,
        }
        if self.max_capture_bytes is not None:
            snapshot["max_capture_bytes"] = self.max_capture_bytes
        serialized = canonical(snapshot)
        if any(secret in serialized for secret in self.secrets):
            raise ValueError("snapshot contains a supplied secret literal")
        await self.transport.validate_steps(self.spec.request.steps)
        await self.transport.verify_assets()
        await _disk_call(self.store.initialize, snapshot, resume=resume)
        self.capture_budget = (
            await _disk_call(CaptureBudget, self.store.root, self.max_capture_bytes)
            if self.max_capture_bytes is not None
            else None
        )
        self._quota_exhausted = asyncio.Event()
        # Verify all completed checkpoints before any new network request.
        history = {}
        for case in cases:
            attempts = await _disk_call(self.store.attempts, case.case_id)
            history[case.case_id] = attempts
            for attempt in attempts:
                if attempt["status"] == "completed":
                    await _disk_call(
                        self.store.verify_completed_artifacts,
                        case.case_id,
                        attempt["attempt_index"],
                    )
        queue = asyncio.Queue()
        counts = {"completed": 0, "failed": 0, "blocked": 0}
        for index, case in enumerate(cases, 1):
            if any(a["status"] == "completed" for a in history[case.case_id]):
                counts["completed"] += 1
            else:
                queue.put_nowait((index, case))

        async def worker():
            while not queue.empty() and not self._quota_exhausted.is_set():
                index, case = queue.get_nowait()
                result = await self._case(run_id, index, case, history[case.case_id])
                counts[result] += 1

        tasks = [
            asyncio.create_task(worker())
            for _ in range(min(self.concurrency, len(cases)))
        ]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await _disk_call(self.store.set_status, "interrupted")
            raise
        status = "completed" if counts["completed"] == len(cases) else "failed"
        counts["blocked"] += queue.qsize()
        await _disk_call(self.store.set_status, status)
        total = 0
        for case in cases:
            total += len(await _disk_call(self.store.attempts, case.case_id))
        summary = EffectSummary(
            run_id,
            len(cases),
            counts["completed"],
            counts["failed"],
            counts["blocked"],
            total,
        )
        await _disk_call(self.store.save_summary, asdict(summary))
        return summary

    async def _case(
        self, run_id: str, index: int, case: DatasetCase, history: list[dict]
    ) -> str:
        if any(a["status"] == "completed" for a in history):
            return "completed"
        used = history[-1]["attempt_index"] if history else 0
        if used >= self.retry.max_attempts:
            return "failed"
        if history:
            last = history[-1]
            if not self.retry.replay_from_start:
                return "blocked"
            if last["status"] == "failed" and last["next_retry_utc"] is None:
                return "failed"
            if last["next_retry_utc"]:
                remaining = (
                    datetime.fromisoformat(last["next_retry_utc"])
                    - datetime.now(timezone.utc)
                ).total_seconds()
                if remaining > 0:
                    await self._wait_for_retry(remaining)
        runner = WorkflowRunner(self.spec)
        for attempt_index in range(used + 1, self.retry.max_attempts + 1):
            if self._quota_exhausted.is_set():
                return "blocked"
            await _disk_call(self.store.start_attempt, case.case_id, attempt_index)
            identity = TransactionIdentity(
                run_id, index, case.case_id, attempt_index=attempt_index
            )
            adapter = HttpWorkflowAttempt(
                self.transport,
                self.spec,
                identity=identity,
                stream_profiles=self.stream_profiles,
                store=self.store,
                capture_limit_bytes=self.capture_limit,
                secret_literals=self.secrets,
                capture_budget=self.capture_budget,
            )
            try:
                result = await runner.run(
                    case, identity, adapter, timeout_seconds=self.timeout
                )
                if result.error_code == "CAPTURE_QUOTA_EXCEEDED":
                    self._quota_exhausted.set()
                for step in result.steps:
                    record = dict(adapter.facts.get(step.step_id, {}))
                    record.update(status=step.status, error_code=step.error_code)
                    if step.http_status is not None:
                        record["http_status"] = step.http_status
                    await _disk_call(
                        self.store.write_step,
                        case.case_id,
                        attempt_index,
                        step.step_id,
                        record,
                    )
                failed_step = next(
                    (step.step_id for step in result.steps if step.status == "failed"),
                    None,
                )
                http_status = adapter.facts.get(failed_step, {}).get("http_status")
                retry = (
                    not result.success
                    and attempt_index < self.retry.max_attempts
                    and self.retry.permits(result.error_code, http_status)
                )
                next_retry = (
                    (
                        datetime.now(timezone.utc)
                        + timedelta(seconds=self.retry.delay(attempt_index))
                    ).isoformat()
                    if retry
                    else None
                )
                if result.success:
                    await _disk_call(
                        self.store.verify_completed_artifacts,
                        case.case_id,
                        attempt_index,
                    )
                await _disk_call(
                    self.store.finish_attempt,
                    case.case_id,
                    attempt_index,
                    status="completed" if result.success else "failed",
                    error_code=result.error_code,
                    next_retry_utc=next_retry,
                )
            except BaseException:
                await _disk_call(
                    self.store.interrupt_attempt, case.case_id, attempt_index
                )
                raise
            if result.success:
                return "completed"
            if not retry:
                return "failed"
            await self._wait_for_retry(self.retry.delay(attempt_index))
        raise RunStoreError("RUN_STORE_ERROR", "invalid_attempt_budget")

    async def _wait_for_retry(self, delay: float) -> None:
        # A different worker exhausting the Run allowance stops pending retries.
        try:
            await asyncio.wait_for(self._quota_exhausted.wait(), timeout=delay)
        except TimeoutError:
            pass

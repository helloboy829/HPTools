"""Fixed-concurrency, count/duration transactions with cyclic data and no retries."""

import asyncio
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
from time import perf_counter

from aiperf.application.http_workflow import HttpWorkflowAttempt
from aiperf.application.serialization import case_document, workflow_document
from aiperf.datasets.models import DatasetCase
from aiperf.persistence.capture import _disk_call
from aiperf.persistence.run_store import RunStore
from aiperf.protocols import CVMetricProfile, GenerationProfile
from aiperf.protocols.cv import resolve_cv_observation
from aiperf.tokenization.estimators import GENERIC_ESTIMATOR_VERSION
from aiperf.transport import AiohttpTransport
from aiperf.workflows import (
    TransactionIdentity,
    WorkflowError,
    WorkflowRunner,
    WorkflowSpec,
)
from aiperf.workflows.models import identifier, positive_number


@dataclass(frozen=True, slots=True)
class PerformanceConfig:
    concurrency: int
    transaction_timeout_seconds: float
    drain_timeout_seconds: float
    request_count: int | None = None
    duration_seconds: float | None = None
    measurement_scope: str = "end_to_end"
    call_only_start_step: str | None = None
    remote_ids_reusable: bool = False
    prepared_ttl_seconds: float | None = None

    def __post_init__(self) -> None:
        if type(self.concurrency) is not int or not 1 <= self.concurrency <= 100:
            raise ValueError("concurrency must be in 1..100")
        positive_number(self.transaction_timeout_seconds)
        positive_number(self.drain_timeout_seconds)
        if (self.request_count is None) == (self.duration_seconds is None):
            raise ValueError("choose exactly one of request_count or duration_seconds")
        if self.request_count is not None and (
            type(self.request_count) is not int or self.request_count < 1
        ):
            raise ValueError("request_count must be a positive integer")
        if self.duration_seconds is not None:
            positive_number(self.duration_seconds)
        if type(self.remote_ids_reusable) is not bool:
            raise ValueError("remote_ids_reusable must be boolean")
        if self.measurement_scope == "call_only":
            identifier(self.call_only_start_step)
            if not self.remote_ids_reusable:
                raise ValueError(
                    "call_only requires explicit permission to reuse remote IDs"
                )
            positive_number(self.prepared_ttl_seconds)
        elif (
            self.measurement_scope != "end_to_end"
            or self.call_only_start_step is not None
            or self.remote_ids_reusable
            or self.prepared_ttl_seconds is not None
        ):
            raise ValueError("invalid measurement scope or preparation options")


@dataclass(frozen=True, slots=True)
class PerformanceSummary:
    run_id: str
    status: str
    stop_reason: str
    scheduled_count: int
    completed_count: int
    success_count: int
    failed_count: int
    cancelled_count: int
    http_requests: int
    received_bytes: int
    max_in_flight: int
    elapsed_seconds: float
    transactions_per_second: float
    error_counts: dict[str, int]
    preparation_http_requests: int = 0
    preparation_seconds: float = 0
    measurement_scope: str = "end_to_end"
    ttft_ms: None = None
    ttft_unavailable_reason: str = "protocol_adapter_not_configured"


class PerformanceCoordinator:
    def __init__(
        self,
        spec: WorkflowSpec,
        transport: AiohttpTransport,
        store: RunStore,
        config: PerformanceConfig,
        *,
        stream_profiles: dict[str, GenerationProfile] | None = None,
        tokenizer_registry: object | None = None,
        cv_profiles: dict[str, CVMetricProfile] | None = None,
    ) -> None:
        if not isinstance(config, PerformanceConfig):
            raise TypeError("config must be a validated PerformanceConfig")
        self.spec = deepcopy(spec)
        if any(policy.response_check is not None for policy in self.spec.policies):
            raise ValueError("performance cannot carry a business response check")
        self.transport = transport
        self.store = store
        self.config = config
        self.stream_profiles = dict(stream_profiles or {})
        if tokenizer_registry is not None and (
            not callable(getattr(tokenizer_registry, "count", None))
            or not callable(getattr(tokenizer_registry, "snapshot", None))
        ):
            raise TypeError(
                "tokenizer_registry must provide count and snapshot methods"
            )
        self.tokenizer_registry = tokenizer_registry
        self.cv_profiles = dict(cv_profiles or {})
        step_order = {
            step.step_id: index for index, step in enumerate(self.spec.request.steps)
        }
        if not set(self.cv_profiles).issubset(step_order):
            raise ValueError("CV profiles must reference workflow steps")
        if any(
            not isinstance(profile, CVMetricProfile)
            for profile in self.cv_profiles.values()
        ):
            raise TypeError("cv_profiles values must be CVMetricProfile instances")
        if config.measurement_scope == "call_only":
            ids = [step.step_id for step in self.spec.request.steps]
            if (
                config.call_only_start_step not in ids
                or ids.index(config.call_only_start_step) == 0
            ):
                raise ValueError("call_only requires a business step after preparation")
        if config.measurement_scope == "call_only" and self.cv_profiles:
            start_order = step_order[config.call_only_start_step]
            if any(step_order[step_id] < start_order for step_id in self.cv_profiles):
                raise ValueError("CV profiles must be in the measured call_only scope")

    async def run(
        self, run_id: str, cases: tuple[DatasetCase, ...]
    ) -> PerformanceSummary:
        identifier(run_id)
        if (
            not isinstance(cases, tuple)
            or not cases
            or any(not isinstance(c, DatasetCase) for c in cases)
            or len({c.case_id for c in cases}) != len(cases)
        ):
            raise ValueError("cases must be a nonempty tuple of distinct cases")
        cases = deepcopy(cases)
        # Validate every configured fact before network preflight or any send,
        # but do not retain a second per-case copy of the entire dataset.
        for case in cases:
            for profile in self.cv_profiles.values():
                resolve_cv_observation(case, profile)
        # Save hashes only: no business dataset or response bodies in this journal.
        import hashlib

        from aiperf.persistence.run_store import canonical

        snapshot = {
            "format": "aiperf-local-performance/1",
            "run_id": run_id,
            "workflow_sha256": hashlib.sha256(
                canonical(workflow_document(self.spec))
            ).hexdigest(),
            "dataset_sha256": hashlib.sha256(
                canonical([case_document(c) for c in cases])
            ).hexdigest(),
            "config": asdict(self.config),
            "streaming_profiles": {
                key: asdict(value) for key, value in self.stream_profiles.items()
            },
            "token_estimator_version": GENERIC_ESTIMATOR_VERSION,
            "tokenizer_profiles": (
                self.tokenizer_registry.snapshot()
                if self.tokenizer_registry is not None
                else []
            ),
            "cv_profiles": {
                step_id: asdict(profile)
                for step_id, profile in self.cv_profiles.items()
            },
            "transport": self.transport.configuration_facts(),
        }
        await self.transport.validate_steps(self.spec.request.steps)
        await self.transport.verify_assets()
        await _disk_call(self.store.initialize, snapshot, resume=False)
        pending = set()
        scheduled = completed = successes = failures = cancelled = http_requests = (
            received
        ) = maximum = 0
        errors = Counter()
        started = perf_counter()
        deadline = (
            started + self.config.duration_seconds
            if self.config.duration_seconds is not None
            else None
        )
        runner = WorkflowRunner(self.spec)
        prepared = {}
        expires_at = None
        preparation_http = 0
        preparation_seconds = 0
        if self.config.measurement_scope == "call_only":
            start_step = self.config.call_only_start_step
            ids = [step.step_id for step in self.spec.request.steps]
            if start_step not in ids or ids.index(start_step) == 0:
                raise ValueError(
                    "call_only must select a business step after preparation steps"
                )
            preparation_started = perf_counter()
            try:
                for index, case in enumerate(cases, 1):
                    key = f"prepare-{index}"
                    await _disk_call(self.store.start_attempt, key, 1)
                    adapter = HttpWorkflowAttempt(
                        self.transport,
                        self.spec,
                        identity=TransactionIdentity(run_id, index, case.case_id),
                        stream_profiles=self.stream_profiles,
                        tokenizer_registry=self.tokenizer_registry,
                        cv_profiles=self.cv_profiles,
                        cv_observations={
                            step_id: resolve_cv_observation(case, profile)
                            for step_id, profile in self.cv_profiles.items()
                        },
                    )
                    result = await runner.run(
                        case,
                        adapter.identity,
                        adapter,
                        timeout_seconds=self.config.transaction_timeout_seconds,
                        stop_before_step=start_step,
                    )
                    context_expires = perf_counter() + self.config.prepared_ttl_seconds
                    preparation_http += sum(
                        bool(v.get("network_attempted")) for v in adapter.facts.values()
                    )
                    await _disk_call(
                        self.store.write_step,
                        key,
                        1,
                        "preparation",
                        {
                            "source_case_id": case.case_id,
                            "success": result.success,
                            "error_code": result.error_code,
                            "steps": [
                                dict(
                                    asdict(s),
                                    **{
                                        k: v
                                        for k, v in adapter.facts.get(
                                            s.step_id, {}
                                        ).items()
                                        if k
                                        in {
                                            "network_attempted",
                                            "generation",
                                            "cv_metrics",
                                            "received_bytes",
                                            "elapsed_ms",
                                        }
                                    },
                                )
                                for s in result.steps
                            ],
                            "phase": "preparation",
                        },
                    )
                    await _disk_call(
                        self.store.finish_attempt,
                        key,
                        1,
                        status="completed" if result.success else "failed",
                        error_code=result.error_code,
                    )
                    if not result.success:
                        summary = PerformanceSummary(
                            run_id,
                            "failed",
                            "preparation_failed",
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            {result.error_code: 1},
                            preparation_http,
                            perf_counter() - preparation_started,
                            measurement_scope="call_only",
                        )
                        await _disk_call(
                            self.store.save_summary,
                            asdict(summary),
                            status=summary.status,
                        )
                        return summary
                    prepared[case.case_id] = deepcopy(result.extracted)
                    expires_at = (
                        min(expires_at, context_expires)
                        if expires_at is not None
                        else context_expires
                    )
            except BaseException:
                await _disk_call(self.store.set_status, "interrupted")
                raise
            preparation_seconds = perf_counter() - preparation_started
            # Preparation is excluded from the formal dispatch and metric window.
            started = perf_counter()
            deadline = (
                started + self.config.duration_seconds
                if self.config.duration_seconds is not None
                else None
            )

        async def execute(index):
            case = cases[(index - 1) % len(cases)]
            cycle = (index - 1) // len(cases)
            key = f"request-{index}"
            identity = TransactionIdentity(run_id, index, case.case_id, cycle)
            adapter = HttpWorkflowAttempt(
                self.transport,
                self.spec,
                identity=identity,
                stream_profiles=self.stream_profiles,
                tokenizer_registry=self.tokenizer_registry,
                cv_profiles=self.cv_profiles,
                cv_observations={
                    step_id: resolve_cv_observation(case, profile)
                    for step_id, profile in self.cv_profiles.items()
                },
            )

            async def measured_send(step):
                if expires_at is not None and perf_counter() >= expires_at:
                    raise WorkflowError(
                        "PREPARED_CONTEXT_EXPIRED", "prepared_reference_expired"
                    )
                return await adapter(step)

            try:
                await _disk_call(self.store.start_attempt, key, 1)
                result = await runner.run(
                    case,
                    identity,
                    measured_send,
                    timeout_seconds=self.config.transaction_timeout_seconds,
                    start_at_step=self.config.call_only_start_step,
                    initial_extracted=prepared.get(case.case_id),
                )
                record = {
                    "source_case_id": case.case_id,
                    "request_index": index,
                    "cycle_index": cycle,
                    "attempt_index_in_run": 1,
                    "success": result.success,
                    "error_code": result.error_code,
                    "duration_ms": result.duration_ms,
                    "steps": [
                        dict(
                            asdict(step),
                            **{
                                k: v
                                for k, v in adapter.facts.get(step.step_id, {}).items()
                                if k
                                in {
                                    "received_bytes",
                                    "response_complete",
                                    "elapsed_ms",
                                    "network_attempted",
                                    "generation",
                                    "cv_metrics",
                                }
                            },
                        )
                        for step in result.steps
                    ],
                }
                await _disk_call(self.store.write_step, key, 1, "transaction", record)
                await _disk_call(
                    self.store.finish_attempt,
                    key,
                    1,
                    status="completed" if result.success else "failed",
                    error_code=result.error_code,
                )
                return result, adapter.facts
            except asyncio.CancelledError:
                await _disk_call(
                    self.store.write_step,
                    key,
                    1,
                    "transaction",
                    {
                        "source_case_id": case.case_id,
                        "request_index": index,
                        "cycle_index": cycle,
                        "success": False,
                        "error_code": "CANCELLED",
                        "steps": [
                            {"step_id": step_id, **facts}
                            for step_id, facts in adapter.facts.items()
                        ],
                    },
                )
                await _disk_call(self.store.interrupt_attempt, key, 1)
                return None, adapter.facts

        def collect(done):
            nonlocal completed, successes, failures, cancelled, http_requests, received
            for task in done:
                result, facts = task.result()
                http_requests += sum(
                    item.get("http_status") is not None
                    or item.get("network_attempted", False)
                    for item in facts.values()
                )
                received += sum(
                    item.get("received_bytes", 0) for item in facts.values()
                )
                if result is None:
                    cancelled += 1
                    errors["CANCELLED"] += 1
                else:
                    completed += 1
                    successes += int(result.success)
                    failures += int(not result.success)
                    if result.error_code:
                        errors[result.error_code] += 1

        try:
            expired = False
            while True:
                while (
                    len(pending) < self.config.concurrency
                    and (
                        self.config.request_count is None
                        or scheduled < self.config.request_count
                    )
                    and (deadline is None or perf_counter() < deadline)
                    and (expires_at is None or perf_counter() < expires_at)
                ):
                    scheduled += 1
                    pending.add(asyncio.create_task(execute(scheduled)))
                    maximum = max(maximum, len(pending))
                if expires_at is not None and perf_counter() >= expires_at:
                    expired = True
                    break
                if deadline is not None and perf_counter() >= deadline:
                    break
                if not pending:
                    break
                if (
                    self.config.request_count is not None
                    and scheduled == self.config.request_count
                ):
                    break
                stop_at = (
                    min(v for v in (deadline, expires_at) if v is not None)
                    if deadline is not None or expires_at is not None
                    else None
                )
                done, pending = await asyncio.wait(
                    pending,
                    timeout=max(0, stop_at - perf_counter())
                    if stop_at is not None
                    else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                collect(done)
            if pending:
                done, pending = await asyncio.wait(
                    pending, timeout=self.config.drain_timeout_seconds
                )
                collect(done)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending)
                    collect(pending)
        except BaseException:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await _disk_call(self.store.set_status, "interrupted")
            raise
        elapsed = perf_counter() - started
        expired = expired or bool(errors.get("PREPARED_CONTEXT_EXPIRED"))
        summary = PerformanceSummary(
            run_id,
            "failed" if expired else "completed",
            "prepared_context_expired"
            if expired
            else "request_count"
            if deadline is None
            else "duration",
            scheduled,
            completed,
            successes,
            failures,
            cancelled,
            http_requests,
            received,
            maximum,
            elapsed,
            completed / elapsed if elapsed else 0,
            dict(errors),
            preparation_http,
            preparation_seconds,
            measurement_scope=self.config.measurement_scope,
        )
        await _disk_call(
            self.store.save_summary, asdict(summary), status=summary.status
        )
        return summary

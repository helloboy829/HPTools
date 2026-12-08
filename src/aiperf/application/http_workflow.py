"""Adapt a single workflow attempt to HTTP and optional durable effect artifacts."""

import asyncio
from dataclasses import asdict

from aiperf.application.serialization import sanitized_request
from aiperf.errors import AIperfError
from aiperf.persistence import ResponseCapture
from aiperf.persistence.budget import CaptureBudget
from aiperf.persistence.capture import _disk_call
from aiperf.persistence.run_store import RunStore, canonical
from aiperf.protocols import (
    CVExecutionObservation,
    CVMetricProfile,
    CVObservation,
    GenerationProfile,
    GenerationTracker,
)
from aiperf.requests import RequestStep
from aiperf.transport import AiohttpTransport
from aiperf.workflows import StepResponse, TransactionIdentity, WorkflowSpec
from aiperf.workflows.models import safe_error_code


class HttpWorkflowAttempt:
    def __init__(
        self,
        transport: AiohttpTransport,
        spec: WorkflowSpec,
        *,
        identity: TransactionIdentity,
        store: RunStore | None = None,
        capture_limit_bytes: int | None = None,
        secret_literals: tuple[bytes, ...] = (),
        capture_budget: CaptureBudget | None = None,
        stream_profiles: dict[str, GenerationProfile] | None = None,
        tokenizer_registry=None,
        cv_profiles: dict[str, CVMetricProfile] | None = None,
        cv_observations: dict[str, CVObservation] | None = None,
    ) -> None:
        self.transport = transport
        self.spec = spec
        self.identity = identity
        self.store = store
        self.capture_limit_bytes = capture_limit_bytes
        self.secret_literals = secret_literals
        self.capture_budget = capture_budget
        self.stream_profiles = dict(stream_profiles or {})
        self.tokenizer_registry = tokenizer_registry
        self.cv_profiles = dict(cv_profiles or {})
        self.cv_observations = dict(cv_observations or {})
        if set(self.cv_observations) - set(self.cv_profiles):
            raise ValueError("CV observations must match configured workflow steps")
        if any(
            not isinstance(value, CVObservation)
            for value in self.cv_observations.values()
        ):
            raise TypeError("CV observations must be CVObservation instances")
        self.generation_trackers = {
            step_id: GenerationTracker(profile)
            for step_id, profile in self.stream_profiles.items()
        }
        self.facts: dict[str, dict] = {}

    def _cv_metrics(self, step_id: str, facts=None, error=None) -> dict | None:
        workload = self.cv_observations.get(step_id)
        if workload is None:
            return None
        details = (
            error.details if isinstance(error, AIperfError) and error.details else {}
        )
        execution = CVExecutionObservation(
            response_bytes=(
                facts.received_bytes
                if facts is not None
                else details.get("received_bytes")
                if type(details.get("received_bytes")) is int
                else None
            ),
            response_complete=(
                facts.response_complete
                if facts is not None
                else details.get("response_complete")
                if type(details.get("response_complete")) is bool
                else None
            ),
            elapsed_ms=(
                facts.elapsed_ms
                if facts is not None
                else details.get("elapsed_ms")
                if type(details.get("elapsed_ms")) in (int, float)
                else None
            ),
        )
        return {**asdict(workload), **asdict(execution)}

    async def _record(self, step_id: str, record: dict) -> None:
        self.facts[step_id] = record
        if self.store is not None:
            await _disk_call(
                self.store.write_step,
                self.identity.case_id,
                self.identity.attempt_index,
                step_id,
                record,
            )

    async def __call__(self, step: RequestStep) -> StepResponse:
        record = {"status": "running", "input": None, "output": None}
        capture = output = None
        facts = None
        tracker = self.generation_trackers.get(step.step_id)
        generation_result = None

        async def observe_chunk(chunk: bytes, elapsed_ms: float):
            if tracker is not None:
                tracker.feed(chunk, elapsed_ms)

        def serialized_generation():
            nonlocal generation_result
            if tracker is None or generation_result is not None:
                return None
            generation_result = tracker.finish(tokenizer=self.tokenizer_registry)
            result = asdict(generation_result)
            # Performance protocol facts may contain derived text counts, never
            # the answer text itself. Effect raw bodies remain in ResponseCapture.
            result.pop("output_text", None)
            return result

        def observed():
            record["network_attempted"] = True

        try:
            if self.store is not None:
                capture = ResponseCapture(
                    self.store.root,
                    max_bytes=self.capture_limit_bytes,
                    secret_literals=self.secret_literals,
                    budget=self.capture_budget,
                )
                async with capture:
                    await capture.write(canonical(sanitized_request(step)))
                record["input"] = asdict(capture.artifact)
                # Persist intent before network I/O. A crash leaves an uncertain step.
                await self._record(step.step_id, record)
                output = ResponseCapture(
                    self.store.root,
                    max_bytes=self.capture_limit_bytes,
                    secret_literals=self.secret_literals,
                    budget=self.capture_budget,
                )
                async with output:
                    facts = await self.transport.send(
                        step,
                        response_sink=output.write,
                        chunk_observer=observe_chunk if tracker is not None else None,
                        request_observer=observed,
                    )
                record["output"] = asdict(output.artifact)
            else:
                facts = await self.transport.send(
                    step,
                    chunk_observer=observe_chunk if tracker is not None else None,
                    request_observer=observed,
                )
            if tracker is not None:
                record["generation"] = serialized_generation()
            cv_metrics = self._cv_metrics(step.step_id, facts=facts)
            if cv_metrics is not None:
                record["cv_metrics"] = cv_metrics
            record.update(
                status="completed",
                http_status=facts.http_status,
                received_bytes=facts.received_bytes,
                response_complete=facts.response_complete,
                elapsed_ms=facts.elapsed_ms,
            )
            await self._record(step.step_id, record)
            needs_json = any(
                e.step_id == step.step_id and e.source == "json"
                for e in self.spec.extractions
            )
            policy = next(
                (p for p in self.spec.policies if p.step_id == step.step_id), None
            )
            if policy is not None and policy.response_check is not None:
                needs_json = True
            allowed = policy.allowed_statuses if policy else range(200, 300)
            # Error pages often are not JSON. Preserve the HTTP failure instead
            # of replacing it with an extraction error before status evaluation.
            needs_json = needs_json and facts.http_status in allowed
            body = facts.json_body() if needs_json else None
            protocol_complete = facts.response_complete and (
                generation_result is None or generation_result.protocol_complete
            )
            return StepResponse(
                facts.http_status,
                facts.headers,
                body,
                protocol_complete,
                error_code=(
                    generation_result.protocol_error
                    if generation_result is not None
                    and not generation_result.protocol_complete
                    else None
                ),
                json_available=needs_json,
            )
        except BaseException as error:
            if tracker is not None:
                record["generation"] = serialized_generation()
            cv_metrics = self._cv_metrics(step.step_id, facts=facts, error=error)
            if cv_metrics is not None:
                record["cv_metrics"] = cv_metrics
            if capture is not None and capture.artifact is not None:
                record["input"] = asdict(capture.artifact)
            if output is not None and output.artifact is not None:
                record["output"] = asdict(output.artifact)
            record.update(
                status="interrupted"
                if isinstance(error, asyncio.CancelledError)
                else "failed",
                error_code="CANCELLED"
                if isinstance(error, asyncio.CancelledError)
                else safe_error_code(error),
            )
            if isinstance(error, AIperfError) and error.details:
                for key in (
                    "http_status",
                    "received_bytes",
                    "response_complete",
                    "elapsed_ms",
                ):
                    if key in error.details:
                        record[key] = error.details[key]
            if facts is not None:
                record["http_status"] = facts.http_status
            await self._record(step.step_id, record)
            raise

"""One serial workflow attempt; cancellation propagates, no retries at this layer."""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from time import perf_counter

from aiperf.datasets.models import DatasetCase
from aiperf.requests import RequestStep
from aiperf.workflows.binding import bind_step, select
from aiperf.workflows.models import (
    ResponseExtraction,
    StepResponse,
    StepResult,
    TransactionIdentity,
    WorkflowError,
    WorkflowResult,
    WorkflowSpec,
    positive_number,
    safe_error_code,
)

SendStep = Callable[[RequestStep], Awaitable[StepResponse]]


def extract_value(response: StepResponse, rule: ResponseExtraction) -> object:
    if rule.source == "json":
        if not response.json_available:
            raise WorkflowError("EXTRACTION_ERROR", "json_body_unavailable")
        try:
            value = select(response.body_json, rule.pointer)
        except WorkflowError:
            raise WorkflowError("EXTRACTION_ERROR", "response_value_missing") from None
    else:
        values = [
            v
            for k, v in response.headers
            if k.casefold() == rule.header_name.casefold()
        ]
        if len(values) != 1:
            raise WorkflowError("EXTRACTION_ERROR", "missing_or_ambiguous_header")
        value = values[0]
    if value is None:
        if rule.allow_null:
            return None
        raise WorkflowError("EXTRACTION_ERROR", "null_response_value")
    types = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: type(v) is int,
        "number": lambda v: type(v) in (int, float),
        "boolean": lambda v: type(v) is bool,
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "any": lambda v: True,
    }
    if not types[rule.value_type](value):
        raise WorkflowError("EXTRACTION_ERROR", "response_type_mismatch")
    if not rule.allow_empty and (value == "" or value == [] or value == {}):
        raise WorkflowError("EXTRACTION_ERROR", "empty_response_value")
    return deepcopy(value)


class WorkflowRunner:
    def __init__(self, spec: WorkflowSpec) -> None:
        if not isinstance(spec, WorkflowSpec):
            raise TypeError("spec must be a validated WorkflowSpec")
        self.spec = deepcopy(spec)

    async def run(
        self,
        case: DatasetCase,
        identity: TransactionIdentity,
        send_step: SendStep,
        *,
        timeout_seconds: float,
        start_at_step: str | None = None,
        stop_before_step: str | None = None,
        initial_extracted: dict[str, dict[str, object]] | None = None,
    ) -> WorkflowResult:
        positive_number(timeout_seconds)
        if (
            not isinstance(case, DatasetCase)
            or not isinstance(identity, TransactionIdentity)
            or case.case_id != identity.case_id
        ):
            raise ValueError("case and identity must match")
        started = perf_counter()
        results: list[StepResult] = []
        step_ids = [step.step_id for step in self.spec.request.steps]
        start_index = step_ids.index(start_at_step) if start_at_step is not None else 0
        stop_index = (
            step_ids.index(stop_before_step)
            if stop_before_step is not None
            else len(step_ids)
        )
        if start_index >= stop_index:
            raise ValueError("workflow execution range is empty")
        extracted = deepcopy(initial_extracted or {})
        if set(extracted) - set(step_ids[:start_index]):
            raise ValueError(
                "initial context must only reference prepared earlier steps"
            )
        failure = None
        policies = {p.step_id: p for p in self.spec.policies}
        for step in self.spec.request.steps[start_index:stop_index]:
            if failure is not None:
                results.append(
                    StepResult(step.step_id, "skipped", error_code="DEPENDENCY_FAILED")
                )
                continue
            response = None
            try:
                remaining = timeout_seconds - (perf_counter() - started)
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    request = bind_step(step, self.spec.bindings, case, extracted)
                    response = await send_step(request)
                    if not isinstance(response, StepResponse):
                        raise WorkflowError(
                            "WORKFLOW_INTERNAL_ERROR", "invalid_step_response"
                        )
                    if response.error_code:
                        raise WorkflowError(
                            response.error_code, "step_execution_failed"
                        )
                    if not response.protocol_complete:
                        raise WorkflowError("PROTOCOL_ERROR", "response_incomplete")
                    policy = policies.get(step.step_id)
                    allowed = policy.allowed_statuses if policy else range(200, 300)
                    if response.http_status not in allowed:
                        raise WorkflowError("HTTP_STATUS_FAILURE", "status_not_allowed")
                    if policy is not None and policy.response_check is not None:
                        check = policy.response_check
                        try:
                            value = (
                                select(response.body_json, check.pointer)
                                if response.json_available
                                else None
                            )
                        except WorkflowError:
                            value = None
                        if not isinstance(value, str) or value != check.equals:
                            raise WorkflowError(
                                "VALIDATION_FAILURE", "business_status_mismatch"
                            )
                    values = {}
                    for rule in self.spec.extractions:
                        if rule.step_id == step.step_id:
                            values[rule.name] = extract_value(response, rule)
                    extracted[step.step_id] = values
                results.append(
                    StepResult(step.step_id, "completed", response.http_status)
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                failure = (
                    "WORKFLOW_TIMEOUT"
                    if isinstance(error, TimeoutError)
                    else safe_error_code(error)
                )
                # Never persist the callback's message, details or arbitrary code.
                if (
                    not isinstance(failure, str)
                    or not failure.isascii()
                    or not failure.replace("_", "").isalnum()
                    or len(failure) > 128
                ):
                    failure = "WORKFLOW_INTERNAL_ERROR"
                results.append(
                    StepResult(
                        step.step_id,
                        "failed",
                        response.http_status
                        if isinstance(response, StepResponse)
                        else None,
                        failure,
                    )
                )
        return WorkflowResult(
            identity,
            tuple(results),
            failure is None,
            failure,
            (perf_counter() - started) * 1000,
            extracted,
        )

"""Validated, transport-independent workflow definitions and execution facts."""

import re
from dataclasses import dataclass, field
from math import isfinite

from aiperf.datasets.models import parse_json_pointer
from aiperf.errors import AIperfError
from aiperf.requests import BodyKind, RequestSpec


class WorkflowError(AIperfError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(code, "Workflow operation failed", {"reason": reason})


_SAFE_CODES = frozenset(
    {
        "CONNECT_ERROR",
        "CONNECT_TIMEOUT",
        "CONNECTION_RESET",
        "REQUEST_TIMEOUT",
        "DNS_ERROR",
        "TLS_ERROR",
        "REQUEST_BUILD_ERROR",
        "CREDENTIAL_MISSING",
        "TARGET_NOT_AUTHORIZED",
        "TRANSPORT_CLOSED",
        "TRANSPORT_VERSION_ERROR",
        "RESPONSE_TOO_LARGE",
        "RESPONSE_PARSE_ERROR",
        "CAPTURE_WRITE_ERROR",
        "CAPTURE_TOO_LARGE",
        "CAPTURE_QUOTA_EXCEEDED",
        "CAPTURE_STATE_ERROR",
        "CAPTURE_PATH_INVALID",
        "ASSET_NOT_FOUND",
        "ASSET_INTEGRITY_ERROR",
        "ASSET_READ_ERROR",
        "ASSET_WRITE_ERROR",
        "ASSET_PATH_INVALID",
        "BINDING_ERROR",
        "EXTRACTION_ERROR",
        "WORKFLOW_TIMEOUT",
        "WORKFLOW_INTERNAL_ERROR",
        "HTTP_STATUS_FAILURE",
        "VALIDATION_FAILURE",
        "PROTOCOL_ERROR",
        "RUN_STORE_ERROR",
        "ENGINE_INTERNAL_ERROR",
        "CANCELLED",
        "PREPARED_CONTEXT_EXPIRED",
    }
)


def safe_error_code(error: BaseException) -> str:
    return (
        error.code
        if isinstance(error, AIperfError) and error.code in _SAFE_CODES
        else "WORKFLOW_INTERNAL_ERROR"
    )


def identifier(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("identifier must contain 1..128 ASCII letters, digits, _ or -")


def positive_number(value: float) -> None:
    if type(value) not in (int, float) or not isfinite(value) or value <= 0:
        raise ValueError("value must be a finite positive number")


@dataclass(frozen=True, slots=True)
class StepBinding:
    step_id: str
    source_pointer: str
    target_kind: str
    target_pointer: str = ""
    target_index: int | None = None
    source_step: str | None = None
    source_name: str | None = None
    encoding: str = "identity"

    def __post_init__(self) -> None:
        identifier(self.step_id)
        parse_json_pointer(self.source_pointer)
        parse_json_pointer(self.target_pointer)
        if (self.source_step is None) != (self.source_name is None):
            raise ValueError("step sources require both source_step and source_name")
        if self.source_step is not None:
            identifier(self.source_step)
            identifier(self.source_name)
        if self.encoding not in {"identity", "json_string"}:
            raise ValueError("unsupported binding encoding")
        indexed = {"query", "header", "form", "multipart"}
        if self.target_kind not in indexed | {"json_body", "text", "binary"}:
            raise ValueError("unsupported binding target")
        if self.target_kind in indexed:
            if (
                type(self.target_index) is not int
                or self.target_index < 0
                or self.target_pointer
            ):
                raise ValueError("ordered targets require only a nonnegative index")
        elif self.target_index is not None or (
            self.target_kind != "json_body" and self.target_pointer
        ):
            raise ValueError("invalid binding target location")


@dataclass(frozen=True, slots=True)
class ResponseExtraction:
    step_id: str
    name: str
    pointer: str = ""
    source: str = "json"
    header_name: str | None = None
    value_type: str = "string"
    allow_null: bool = False
    allow_empty: bool = False

    def __post_init__(self) -> None:
        identifier(self.step_id)
        identifier(self.name)
        parse_json_pointer(self.pointer)
        if self.source not in {"json", "header"}:
            raise ValueError("unsupported extraction source")
        if self.source == "header":
            if (
                self.pointer
                or not isinstance(self.header_name, str)
                or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", self.header_name)
            ):
                raise ValueError("header extraction requires only a valid header name")
        elif self.header_name is not None:
            raise ValueError("JSON extraction cannot specify a header")
        if self.value_type not in {
            "string",
            "integer",
            "number",
            "boolean",
            "object",
            "array",
            "any",
        }:
            raise ValueError("unsupported extraction type")
        if type(self.allow_null) is not bool or type(self.allow_empty) is not bool:
            raise ValueError("extraction flags must be boolean")


@dataclass(frozen=True, slots=True)
class JsonResponseCheck:
    pointer: str
    equals: str = field(repr=False)

    def __post_init__(self) -> None:
        if not parse_json_pointer(self.pointer) or len(self.pointer) > 512:
            raise ValueError("response check requires a non-root JSON pointer")
        if not isinstance(self.equals, str) or not 1 <= len(self.equals) <= 128:
            raise ValueError("response check requires a short string")
        self.pointer.encode("utf-8")
        self.equals.encode("utf-8")


@dataclass(frozen=True, slots=True)
class StepPolicy:
    step_id: str
    allowed_statuses: tuple[int, ...] = tuple(range(200, 300))
    response_check: JsonResponseCheck | None = None

    def __post_init__(self) -> None:
        identifier(self.step_id)
        if (
            not isinstance(self.allowed_statuses, tuple)
            or not self.allowed_statuses
            or any(
                type(status) is not int or not 100 <= status <= 599
                for status in self.allowed_statuses
            )
        ):
            raise ValueError(
                "allowed_statuses must be a nonempty tuple of HTTP statuses"
            )
        if len(set(self.allowed_statuses)) != len(self.allowed_statuses):
            raise ValueError("duplicate HTTP statuses")
        if self.response_check is not None and not isinstance(
            self.response_check, JsonResponseCheck
        ):
            raise TypeError("invalid JSON response check")


@dataclass(frozen=True, slots=True)
class WorkflowSpec:
    request: RequestSpec = field(repr=False)
    bindings: tuple[StepBinding, ...] = ()
    extractions: tuple[ResponseExtraction, ...] = ()
    policies: tuple[StepPolicy, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.request, RequestSpec):
            raise TypeError("request must be a RequestSpec")
        for values, model in (
            (self.bindings, StepBinding),
            (self.extractions, ResponseExtraction),
            (self.policies, StepPolicy),
        ):
            if not isinstance(values, tuple) or any(
                not isinstance(value, model) for value in values
            ):
                raise TypeError(
                    "workflow definitions must use tuples of validated models"
                )
        steps = {step.step_id: index for index, step in enumerate(self.request.steps)}
        for step_id in steps:
            identifier(step_id)
        names = {(item.step_id, item.name) for item in self.extractions}
        if len(names) != len(self.extractions) or len(
            {p.step_id for p in self.policies}
        ) != len(self.policies):
            raise ValueError("duplicate extraction or step policy")
        for item in (*self.extractions, *self.policies, *self.bindings):
            if item.step_id not in steps:
                raise ValueError("unknown workflow step")
        targets: dict[tuple[str, str], list[tuple[str, ...]]] = {}
        for binding in self.bindings:
            if binding.source_step is not None and (
                binding.source_step not in steps
                or steps[binding.source_step] >= steps[binding.step_id]
                or (binding.source_step, binding.source_name) not in names
            ):
                raise ValueError(
                    "bindings must reference a declared earlier extraction"
                )
            step = self.request.steps[steps[binding.step_id]]
            kind = binding.target_kind
            expected = {
                "json_body": BodyKind.JSON,
                "form": BodyKind.FORM,
                "multipart": BodyKind.MULTIPART,
                "text": BodyKind.TEXT,
                "binary": BodyKind.BINARY,
            }
            if kind in expected and step.body.kind is not expected[kind]:
                raise ValueError("binding target does not match body kind")
            if binding.target_index is not None:
                items = (
                    step.query
                    if kind == "query"
                    else step.headers
                    if kind == "header"
                    else step.body.parts
                    if kind == "multipart"
                    else step.body.value
                )
                if not isinstance(items, tuple) or binding.target_index >= len(items):
                    raise ValueError("binding target index is outside the request")
                path = (str(binding.target_index),)
            else:
                path = parse_json_pointer(binding.target_pointer)
            prior = targets.setdefault((binding.step_id, kind), [])
            if any(
                path[: len(other)] == other or other[: len(path)] == path
                for other in prior
            ):
                raise ValueError("duplicate or overlapping binding targets")
            prior.append(path)


@dataclass(frozen=True, slots=True)
class TransactionIdentity:
    run_id: str
    request_index: int
    case_id: str = field(repr=False)
    cycle_index: int = 0
    attempt_index: int = 1

    def __post_init__(self) -> None:
        identifier(self.run_id)
        if not isinstance(self.case_id, str) or not self.case_id.strip():
            raise ValueError("case_id is required")
        for value, minimum in (
            (self.request_index, 1),
            (self.cycle_index, 0),
            (self.attempt_index, 1),
        ):
            if type(value) is not int or value < minimum:
                raise ValueError("invalid transaction index")


@dataclass(frozen=True, slots=True)
class StepResponse:
    http_status: int | None
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    body_json: object = field(default=None, repr=False)
    protocol_complete: bool = True
    error_code: str | None = None
    json_available: bool = True

    def __post_init__(self) -> None:
        if self.http_status is not None and (
            type(self.http_status) is not int or not 100 <= self.http_status <= 599
        ):
            raise ValueError("invalid HTTP status")
        if not isinstance(self.headers, tuple) or any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or any(not isinstance(v, str) for v in pair)
            for pair in self.headers
        ):
            raise ValueError("invalid response headers")
        if (
            type(self.protocol_complete) is not bool
            or type(self.json_available) is not bool
        ):
            raise ValueError("response flags must be boolean")
        if self.error_code is not None:
            identifier(self.error_code)


@dataclass(frozen=True, slots=True)
class StepResult:
    step_id: str
    status: str
    http_status: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    identity: TransactionIdentity
    steps: tuple[StepResult, ...]
    success: bool
    error_code: str | None
    duration_ms: float
    extracted: dict[str, dict[str, object]] = field(default_factory=dict, repr=False)

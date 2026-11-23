"""Execution result and lifecycle models."""

from dataclasses import dataclass
from enum import Enum
from math import isfinite


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class RequestStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RequestErrorCode(str, Enum):
    """Stable error categories shared by request results and reports."""

    DNS_ERROR = "DNS_ERROR"
    CONNECT_ERROR = "CONNECT_ERROR"
    TLS_ERROR = "TLS_ERROR"
    CONNECT_TIMEOUT = "CONNECT_TIMEOUT"
    REQUEST_TIMEOUT = "REQUEST_TIMEOUT"
    CONNECTION_RESET = "CONNECTION_RESET"
    HTTP_STATUS_FAILURE = "HTTP_STATUS_FAILURE"
    VALIDATION_FAILURE = "VALIDATION_FAILURE"
    REQUEST_BUILD_ERROR = "REQUEST_BUILD_ERROR"
    PACKAGE_VALIDATION_ERROR = "PACKAGE_VALIDATION_ERROR"
    CANCELLED = "CANCELLED"
    ENGINE_INTERNAL_ERROR = "ENGINE_INTERNAL_ERROR"


@dataclass(frozen=True, slots=True)
class RequestResult:
    index: int
    status: RequestStatus
    duration_ms: float
    success: bool
    error_code: RequestErrorCode | str | None = None
    http_status: int | None = None

    def __post_init__(self) -> None:
        if type(self.index) is not int or self.index < 1:
            raise ValueError("request index must be at least 1")
        if isinstance(self.duration_ms, bool) or not isinstance(self.duration_ms, (int, float)):
            raise ValueError("request duration must be a number")
        if not isfinite(self.duration_ms) or self.duration_ms < 0:
            raise ValueError("request duration must be finite and not negative")
        if not isinstance(self.status, RequestStatus):
            raise ValueError("request status must be a RequestStatus")
        if type(self.success) is not bool:
            raise ValueError("success must be a boolean")
        if self.error_code is not None and (
            not isinstance(self.error_code, str) or not self.error_code.strip()
        ):
            raise ValueError("error code must be a nonempty string")
        if self.http_status is not None:
            if isinstance(self.http_status, bool) or not isinstance(self.http_status, int):
                raise ValueError("http status must be an integer")
            if not 100 <= self.http_status <= 599:
                raise ValueError("http status must be between 100 and 599")

        if self.status is RequestStatus.COMPLETED:
            if self.success and self.error_code is not None:
                raise ValueError("successful request cannot have an error code")
            if not self.success and self.error_code is None:
                raise ValueError("completed failure requires an error code")
        else:
            if self.success:
                raise ValueError("non-completed request cannot be successful")
            if self.error_code is None:
                raise ValueError("non-completed request requires an error code")

        if self.error_code == RequestErrorCode.HTTP_STATUS_FAILURE and self.http_status is None:
            raise ValueError("HTTP_STATUS_FAILURE requires an http status")


@dataclass(frozen=True, slots=True)
class RunSummary:
    status: RunStatus
    requested_count: int
    scheduled_count: int
    completed_count: int
    success_count: int
    failed_count: int
    cancelled_count: int
    max_in_flight: int

    def __post_init__(self) -> None:
        counts = (
            self.requested_count,
            self.scheduled_count,
            self.completed_count,
            self.success_count,
            self.failed_count,
            self.cancelled_count,
            self.max_in_flight,
        )
        if any(count < 0 for count in counts):
            raise ValueError("run counts must not be negative")
        if self.scheduled_count > self.requested_count:
            raise ValueError("scheduled count cannot exceed requested count")
        if self.completed_count != self.success_count + self.failed_count:
            raise ValueError("completed count must equal success plus failed counts")
        if self.scheduled_count != self.completed_count + self.cancelled_count:
            raise ValueError("scheduled count must equal completed plus cancelled counts")
        if self.max_in_flight > self.scheduled_count:
            raise ValueError("maximum in-flight count cannot exceed scheduled count")

"""Explicit local execution policies. Performance cannot enable retries."""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 1
    delay_seconds: float = 0
    max_delay_seconds: float = 0
    backoff: str = "fixed"
    retryable_conditions: tuple[str, ...] = ()
    replay_from_start: bool = False

    def __post_init__(self) -> None:
        # Deployment guardrails, not a claim about user-selected presets.
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 100:
            raise ValueError(
                "max_attempts must be in 1..100, including the initial attempt"
            )
        for value in (self.delay_seconds, self.max_delay_seconds):
            if (
                type(value) not in (float, int)
                or not isfinite(value)
                or not 0 <= value <= 86400
            ):
                raise ValueError("retry delays must be finite and in 0..86400 seconds")
        if (
            self.backoff not in {"fixed", "exponential"}
            or type(self.replay_from_start) is not bool
        ):
            raise ValueError("invalid retry strategy")
        if self.max_delay_seconds < self.delay_seconds:
            raise ValueError("maximum retry delay must cover the initial delay")
        if (
            not isinstance(self.retryable_conditions, tuple)
            or len(set(self.retryable_conditions)) != len(self.retryable_conditions)
            or any(not isinstance(v, str) or not v for v in self.retryable_conditions)
        ):
            raise ValueError("retry conditions must be distinct strings")
        if self.max_attempts == 1:
            if (
                self.delay_seconds
                or self.max_delay_seconds
                or self.retryable_conditions
            ):
                raise ValueError("disabled retries cannot carry active retry settings")
        elif (
            not self.replay_from_start
            or not self.retryable_conditions
            or self.delay_seconds <= 0
        ):
            raise ValueError(
                "retries require explicit replay permission, conditions and positive delay"
            )
        if self.max_attempts > 1:
            allowed = {
                "CONNECT_ERROR",
                "CONNECT_TIMEOUT",
                "CONNECTION_RESET",
                "REQUEST_TIMEOUT",
                "WORKFLOW_TIMEOUT",
                "DNS_ERROR",
                "HTTP_429",
            } | {f"HTTP_{status}" for status in range(500, 600)}
            if set(self.retryable_conditions) - allowed:
                raise ValueError(
                    "unsupported retry condition; configuration/authentication errors cannot be retried"
                )

    def delay(self, completed_attempt: int) -> float:
        return min(
            self.max_delay_seconds,
            self.delay_seconds
            * (
                2 ** min(completed_attempt - 1, 99)
                if self.backoff == "exponential"
                else 1
            ),
        )

    def permits(self, error_code: str | None, http_status: int | None) -> bool:
        return error_code in self.retryable_conditions or (
            error_code == "HTTP_STATUS_FAILURE"
            and f"HTTP_{http_status}" in self.retryable_conditions
        )

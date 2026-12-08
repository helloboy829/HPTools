"""Configured SSE-to-generation facts; never infer model semantics from names."""

import json
import math
from dataclasses import dataclass

from aiperf.datasets.models import parse_json_pointer
from aiperf.protocols.sse import SSEDecoder, SSEEvent
from aiperf.tokenization.estimators import estimate_text_tokens


@dataclass(frozen=True, slots=True)
class GenerationProfile:
    model_id: str | None = None
    content_event_types: tuple[str, ...] = ("message", "token", "content", "delta")
    finish_event_types: tuple[str, ...] = ("done", "finish", "completed")
    error_event_types: tuple[str, ...] = ("error",)
    usage_event_types: tuple[str, ...] = ("usage",)
    text_pointer: str = ""
    usage_pointer: str | None = None
    finish_pointer: str | None = None
    finish_values: tuple[str, ...] = ()
    one_token_per_content_event: bool = False
    max_event_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        for name in (
            "content_event_types",
            "finish_event_types",
            "error_event_types",
            "usage_event_types",
            "finish_values",
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, tuple)
                or any(not isinstance(item, str) or not item for item in value)
                or len(value) != len(set(value))
            ):
                raise ValueError(f"{name} must contain unique nonempty strings")
        parse_json_pointer(self.text_pointer)
        if self.usage_pointer is not None:
            parse_json_pointer(self.usage_pointer)
        if self.finish_pointer is not None:
            parse_json_pointer(self.finish_pointer)
        if type(self.one_token_per_content_event) is not bool:
            raise ValueError("one_token_per_content_event must be a boolean")
        if type(self.max_event_bytes) is not int or self.max_event_bytes < 1:
            raise ValueError("max_event_bytes must be positive")


@dataclass(frozen=True, slots=True)
class OutputTokenMetric:
    token_count: int
    source: str
    exact: bool
    low_tokens: int | None = None
    high_tokens: int | None = None
    profile_id: str | None = None
    revision: str | None = None
    resource_sha256: str | None = None
    method: str = ""


@dataclass(frozen=True, slots=True)
class GenerationResult:
    protocol_complete: bool
    protocol_error: str | None
    ttft_ms: float | None
    output_text: str
    output_tokens: OutputTokenMetric
    generation_duration_ms: float | None
    estimated_tpot_ms: float | None
    content_event_intervals_ms: tuple[float, ...]
    measured_token_intervals_ms: tuple[float, ...] | None


class GenerationTracker:
    """Consume timestamped transport chunks using one explicit protocol profile."""

    def __init__(self, profile: GenerationProfile) -> None:
        if not isinstance(profile, GenerationProfile):
            raise TypeError("profile must be a GenerationProfile")
        self.profile = profile
        self.decoder = SSEDecoder(max_event_bytes=profile.max_event_bytes)
        self._ttft: float | None = None
        self._last_content_time: float | None = None
        self._content_times: list[float] = []
        self._parts: list[str] = []
        self._usage: int | None = None
        self._complete = False
        self._error: str | None = None
        self._finished = False

    def feed(self, chunk: bytes, elapsed_ms: float) -> None:
        if self._finished:
            raise ValueError("generation tracker is already finished")
        if (
            isinstance(elapsed_ms, bool)
            or not isinstance(elapsed_ms, (int, float))
            or not math.isfinite(elapsed_ms)
            or elapsed_ms < 0
            or (self._last_content_time is not None and elapsed_ms < 0)
        ):
            raise ValueError("elapsed_ms must be finite and nonnegative")
        try:
            events = self.decoder.feed(chunk)
        except ValueError:
            self._error = "SSE_DECODE_ERROR"
            return
        self._consume_events(events, float(elapsed_ms))

    def _consume_events(self, events: tuple[SSEEvent, ...], elapsed_ms: float) -> None:
        for event in events:
            # The SSE protocol defaults an omitted `event:` field to `message`.
            # Normalize here so profiles can describe ordinary OpenAI-style
            # `data:` frames without requiring a nonstandard explicit field.
            event_type = event.event or "message"
            if event_type in self.profile.error_event_types:
                self._error = "SSE_ERROR_EVENT"
                continue
            payload = self._payload(event.data)
            if (
                event_type in self.profile.usage_event_types
                and self.profile.usage_pointer is not None
            ):
                value = self._select(payload, self.profile.usage_pointer)
                if type(value) is int and value >= 0:
                    self._usage = value
            if event_type in self.profile.content_event_types:
                content = self._select(payload, self.profile.text_pointer)
                if isinstance(content, str) and content:
                    self._parts.append(content)
                    if self._ttft is None:
                        self._ttft = elapsed_ms
                    if self._last_content_time is not None:
                        self._content_times.append(elapsed_ms - self._last_content_time)
                    self._last_content_time = elapsed_ms
            if event_type in self.profile.finish_event_types:
                self._complete = True
            if self.profile.finish_pointer is not None and self.profile.finish_values:
                finish = self._select(payload, self.profile.finish_pointer)
                if isinstance(finish, str) and finish in self.profile.finish_values:
                    self._complete = True
            if event_type == "message" and event.data == "[DONE]":
                self._complete = True
                if self._parts and self._parts[-1] == "[DONE]":
                    self._parts.pop()

    @staticmethod
    def _payload(data: str) -> object:
        try:
            return json.loads(data)
        except (ValueError, RecursionError):
            return data

    @staticmethod
    def _select(payload: object, pointer: str) -> object:
        if pointer == "":
            return payload
        current = payload
        for segment in parse_json_pointer(pointer):
            if isinstance(current, dict) and segment in current:
                current = current[segment]
            elif (
                isinstance(current, list)
                and segment.isascii()
                and segment.isdigit()
                and (segment == "0" or not segment.startswith("0"))
                and int(segment) < len(current)
            ):
                current = current[int(segment)]
            else:
                return None
        return current

    def finish(self, *, tokenizer=None) -> GenerationResult:
        if self._finished:
            raise ValueError("generation tracker can only finish once")
        self._finished = True
        try:
            events = self.decoder.finish()
        except ValueError:
            self._error = self._error or "SSE_DECODE_ERROR"
            events = ()
        self._consume_events(events, self._last_content_time or self._ttft or 0.0)
        if not self._complete and self._error is None:
            self._error = "SSE_FINISH_EVENT_MISSING"
        text = "".join(self._parts)
        token_metric = self._token_metric(tokenizer, text)
        elapsed = (
            self._last_content_time - self._ttft
            if self._ttft is not None and self._last_content_time is not None
            else None
        )
        estimated_tpot = (
            elapsed / (token_metric.token_count - 1)
            if token_metric.token_count > 1 and elapsed is not None
            else None
        )
        measured = (
            tuple(self._content_times)
            if self.profile.one_token_per_content_event and self._content_times
            else None
        )
        return GenerationResult(
            protocol_complete=self._complete and self._error is None,
            protocol_error=self._error,
            ttft_ms=self._ttft,
            output_text=text,
            output_tokens=token_metric,
            generation_duration_ms=elapsed,
            estimated_tpot_ms=estimated_tpot,
            content_event_intervals_ms=tuple(self._content_times),
            measured_token_intervals_ms=measured,
        )

    def _token_metric(self, tokenizer, text: str) -> OutputTokenMetric:
        if self._usage is not None:
            return OutputTokenMetric(
                self._usage,
                "server_usage",
                True,
                profile_id=self.profile.model_id,
                method="configured_server_usage_pointer",
            )
        if tokenizer is not None:
            count = tokenizer.count(self.profile.model_id, text)
            return OutputTokenMetric(
                count.token_count,
                count.source,
                count.exact,
                count.low_tokens,
                count.high_tokens,
                count.profile_id,
                count.revision,
                count.resource_sha256,
                count.method,
            )
        estimate = estimate_text_tokens(text)
        return OutputTokenMetric(
            estimate.estimated_tokens,
            estimate.source,
            False,
            estimate.low_tokens,
            estimate.high_tokens,
            method="output_text_only; " + estimate.method,
        )

"""Explicit CV workload facts and per-request transport observations."""

import math
from dataclasses import dataclass

from aiperf.datasets.models import DatasetCase, parse_json_pointer
from aiperf.security.redaction import is_credential_field


@dataclass(frozen=True, slots=True)
class CVObservation:
    """User-declared workload facts; no fields are inferred from binary data."""

    images: int | None = None
    frames: int | None = None
    pixels: int | None = None
    input_bytes: int | None = None
    width: int | None = None
    height: int | None = None

    def __post_init__(self) -> None:
        for name in ("images", "frames", "pixels", "input_bytes", "width", "height"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be an optional nonnegative integer")


@dataclass(frozen=True, slots=True)
class CVExecutionObservation:
    """Transport facts for one configured CV HTTP step, not workload input."""

    response_bytes: int | None = None
    elapsed_ms: float | None = None
    response_complete: bool | None = None

    def __post_init__(self) -> None:
        if self.response_bytes is not None and (
            type(self.response_bytes) is not int or self.response_bytes < 0
        ):
            raise ValueError("response_bytes must be an optional nonnegative integer")
        if self.elapsed_ms is not None and (
            isinstance(self.elapsed_ms, bool)
            or not isinstance(self.elapsed_ms, (int, float))
            or not math.isfinite(self.elapsed_ms)
            or self.elapsed_ms < 0
        ):
            raise ValueError("elapsed_ms must be an optional finite nonnegative number")
        if (
            self.response_complete is not None
            and type(self.response_complete) is not bool
        ):
            raise ValueError("response_complete must be an optional boolean")


@dataclass(frozen=True, slots=True)
class CVMetricProfile:
    """Explicit DatasetCase.values pointers for one performance workflow step."""

    images_pointer: str | None = None
    frames_pointer: str | None = None
    pixels_pointer: str | None = None
    width_pointer: str | None = None
    height_pointer: str | None = None
    input_bytes_pointer: str | None = None

    def __post_init__(self) -> None:
        pointers = (
            "images_pointer",
            "frames_pointer",
            "pixels_pointer",
            "width_pointer",
            "height_pointer",
            "input_bytes_pointer",
        )
        for name in pointers:
            pointer = getattr(self, name)
            if pointer is None:
                continue
            segments = parse_json_pointer(pointer)
            if len(segments) < 2 or segments[0] != "values":
                raise ValueError(
                    f"{name} must point beneath /values in each DatasetCase"
                )
            if any(is_credential_field(segment) for segment in segments[1:]):
                raise ValueError(f"{name} must not point to a credential-like field")
        if self.images_pointer is None and self.frames_pointer is None:
            raise ValueError(
                "CV profile requires an explicit image or frame count pointer"
            )
        if (self.width_pointer is None) != (self.height_pointer is None):
            raise ValueError("CV profile requires both width and height pointers")
        if self.pixels_pointer is not None and self.width_pointer is not None:
            raise ValueError(
                "CV profile accepts either a pixel count or dimensions, not both"
            )

    @classmethod
    def from_document(cls, document: object) -> "CVMetricProfile":
        if not isinstance(document, dict):
            raise TypeError("CV metric profile must be an object")
        allowed = {
            "images_pointer",
            "frames_pointer",
            "pixels_pointer",
            "width_pointer",
            "height_pointer",
            "input_bytes_pointer",
        }
        if set(document) - allowed:
            raise ValueError("CV metric profile contains unknown fields")
        return cls(**document)


def _case_pointer_value(case: DatasetCase, pointer: str) -> object:
    segments = parse_json_pointer(pointer)
    if len(segments) < 2 or segments[0] != "values":
        raise ValueError("CV metric pointers must resolve beneath DatasetCase.values")
    current: object = case.values
    for segment in segments[1:]:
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
            raise ValueError("CV metric field is missing from a DatasetCase")
    return current


def _count(case: DatasetCase, pointer: str | None, field: str) -> int | None:
    if pointer is None:
        return None
    value = _case_pointer_value(case, pointer)
    minimum = 1 if field in {"width", "height"} else 0
    if type(value) is not int or value < minimum:
        qualifier = "positive" if minimum else "nonnegative"
        raise ValueError(
            f"CV metric field {parse_json_pointer(pointer)[-1]} ({field}) must be an explicit {qualifier} integer"
        )
    return value


def resolve_cv_observation(
    case: DatasetCase, profile: CVMetricProfile
) -> CVObservation:
    """Read only explicitly mapped numeric facts; do not inspect asset contents."""
    if not isinstance(case, DatasetCase):
        raise TypeError("case must be a DatasetCase")
    if not isinstance(profile, CVMetricProfile):
        raise TypeError("profile must be a CVMetricProfile")
    images = _count(case, profile.images_pointer, "images")
    frames = _count(case, profile.frames_pointer, "frames")
    pixels = _count(case, profile.pixels_pointer, "pixels")
    width = _count(case, profile.width_pointer, "width")
    height = _count(case, profile.height_pointer, "height")
    input_bytes = _count(case, profile.input_bytes_pointer, "input_bytes")
    if pixels is None and width is not None and height is not None:
        image_count = images or 0
        frame_count = frames or 0
        if image_count and frame_count:
            raise ValueError(
                "CV dimensions apply to both images and frames; provide an explicit total_pixels field"
            )
        pixels = width * height * (image_count + frame_count)
    return CVObservation(
        images=images,
        frames=frames,
        pixels=pixels,
        input_bytes=input_bytes,
        width=width,
        height=height,
    )


@dataclass(frozen=True, slots=True)
class CVSummary:
    sample_count: int
    total_images: int | None
    total_frames: int | None
    total_pixels: int | None
    input_bytes: int | None
    output_bytes: int | None
    elapsed_seconds: float
    images_per_second: float | None
    frames_per_second: float | None
    requests_per_second: float | None
    image_count_coverage: float
    frame_count_coverage: float
    pixel_count_coverage: float
    input_byte_coverage: float
    response_byte_coverage: float
    response_bytes_complete: bool | None
    complete_response_observations: int
    incomplete_response_observations: int
    observed_step_latency_ms: float | None
    amortized_ms_per_image: float | None
    amortized_ms_per_frame: float | None
    visual_tokens: dict


def summarize_cv(
    observations: tuple[CVObservation, ...],
    *,
    elapsed_seconds: float,
    executions: tuple[CVExecutionObservation, ...] | None = None,
) -> CVSummary:
    if not isinstance(observations, tuple) or any(
        not isinstance(item, CVObservation) for item in observations
    ):
        raise TypeError("observations must be a tuple of CVObservation values")
    if executions is None:
        executions = tuple(CVExecutionObservation() for _ in observations)
    if (
        not isinstance(executions, tuple)
        or len(executions) != len(observations)
        or any(not isinstance(item, CVExecutionObservation) for item in executions)
    ):
        raise TypeError("executions must match the CV workload observations")
    if (
        isinstance(elapsed_seconds, bool)
        or not isinstance(elapsed_seconds, (float, int))
        or not math.isfinite(elapsed_seconds)
        or elapsed_seconds <= 0
    ):
        raise ValueError("elapsed_seconds must be finite and positive")

    def total(name: str) -> int | None:
        values = [getattr(item, name) for item in observations]
        available = [value for value in values if value is not None]
        return sum(available) if available else None

    def coverage(name: str) -> float:
        return (
            sum(getattr(item, name) is not None for item in observations)
            / len(observations)
            if observations
            else 0.0
        )

    images = total("images")
    frames = total("frames")
    pixels = total("pixels")
    input_bytes = total("input_bytes")
    response_values = [item.response_bytes for item in executions]
    known_response_bytes = [value for value in response_values if value is not None]
    response_bytes = sum(known_response_bytes) if known_response_bytes else None
    complete = [
        item.response_complete
        for item in executions
        if item.response_complete is not None
    ]
    elapsed_samples = [
        item.elapsed_ms for item in executions if item.elapsed_ms is not None
    ]
    latency_for_images = sum(
        execution.elapsed_ms
        for observation, execution in zip(observations, executions, strict=True)
        if observation.images is not None
        and observation.images > 0
        and execution.elapsed_ms is not None
    )
    image_latency_samples = sum(
        observation.images is not None and execution.elapsed_ms is not None
        for observation, execution in zip(observations, executions, strict=True)
    )
    latency_for_frames = sum(
        execution.elapsed_ms
        for observation, execution in zip(observations, executions, strict=True)
        if observation.frames is not None
        and observation.frames > 0
        and execution.elapsed_ms is not None
    )
    frame_latency_samples = sum(
        observation.frames is not None and execution.elapsed_ms is not None
        for observation, execution in zip(observations, executions, strict=True)
    )
    return CVSummary(
        sample_count=len(observations),
        total_images=images,
        total_frames=frames,
        total_pixels=pixels,
        input_bytes=input_bytes,
        output_bytes=response_bytes,
        elapsed_seconds=float(elapsed_seconds),
        images_per_second=images / elapsed_seconds if images is not None else None,
        frames_per_second=frames / elapsed_seconds if frames is not None else None,
        requests_per_second=len(observations) / elapsed_seconds
        if observations
        else None,
        image_count_coverage=coverage("images"),
        frame_count_coverage=coverage("frames"),
        pixel_count_coverage=coverage("pixels"),
        input_byte_coverage=coverage("input_bytes"),
        response_byte_coverage=len(known_response_bytes) / len(observations)
        if observations
        else 0.0,
        response_bytes_complete=(
            False
            if any(value is False for value in complete)
            else True
            if observations and len(complete) == len(observations)
            else None
        ),
        complete_response_observations=sum(
            item.response_complete is True for item in executions
        ),
        incomplete_response_observations=sum(
            item.response_complete is False for item in executions
        ),
        observed_step_latency_ms=(
            sum(elapsed_samples) / len(elapsed_samples) if elapsed_samples else None
        ),
        amortized_ms_per_image=(
            latency_for_images
            / sum(
                observation.images or 0
                for observation, execution in zip(observations, executions, strict=True)
                if observation.images is not None
                and observation.images > 0
                and execution.elapsed_ms is not None
            )
            if image_latency_samples
            and sum(
                observation.images or 0
                for observation, execution in zip(observations, executions, strict=True)
                if observation.images is not None
                and observation.images > 0
                and execution.elapsed_ms is not None
            )
            > 0
            else None
        ),
        amortized_ms_per_frame=(
            latency_for_frames
            / sum(
                observation.frames or 0
                for observation, execution in zip(observations, executions, strict=True)
                if observation.frames is not None
                and observation.frames > 0
                and execution.elapsed_ms is not None
            )
            if frame_latency_samples
            and sum(
                observation.frames or 0
                for observation, execution in zip(observations, executions, strict=True)
                if observation.frames is not None
                and observation.frames > 0
                and execution.elapsed_ms is not None
            )
            > 0
            else None
        ),
        visual_tokens={
            "count": None,
            "source": "unavailable",
            "reason": "visual_preprocessor_not_configured",
        },
    )

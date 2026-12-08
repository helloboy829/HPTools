"""Explicit image/frame throughput facts for computer-vision workloads."""

from dataclasses import dataclass
import math


@dataclass(frozen=True, slots=True)
class CVObservation:
    images: int = 0
    frames: int = 0
    pixels: int = 0
    input_bytes: int = 0
    output_bytes: int = 0

    def __post_init__(self) -> None:
        for name in ("images", "frames", "pixels", "input_bytes", "output_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative explicit integer")


@dataclass(frozen=True, slots=True)
class CVSummary:
    sample_count: int
    total_images: int
    total_frames: int
    total_pixels: int
    input_bytes: int
    output_bytes: int
    elapsed_seconds: float
    images_per_second: float | None
    frames_per_second: float | None
    requests_per_second: float | None


def summarize_cv(
    observations: tuple[CVObservation, ...], *, elapsed_seconds: float
) -> CVSummary:
    if not isinstance(observations, tuple) or any(
        not isinstance(item, CVObservation) for item in observations
    ):
        raise TypeError("observations must be a tuple of CVObservation values")
    if (
        isinstance(elapsed_seconds, bool)
        or not isinstance(elapsed_seconds, (float, int))
        or not math.isfinite(elapsed_seconds)
        or elapsed_seconds <= 0
    ):
        raise ValueError("elapsed_seconds must be finite and positive")
    images = sum(item.images for item in observations)
    frames = sum(item.frames for item in observations)
    return CVSummary(
        sample_count=len(observations),
        total_images=images,
        total_frames=frames,
        total_pixels=sum(item.pixels for item in observations),
        input_bytes=sum(item.input_bytes for item in observations),
        output_bytes=sum(item.output_bytes for item in observations),
        elapsed_seconds=float(elapsed_seconds),
        images_per_second=images / elapsed_seconds if images else None,
        frames_per_second=frames / elapsed_seconds if frames else None,
        requests_per_second=len(observations) / elapsed_seconds
        if observations
        else None,
    )

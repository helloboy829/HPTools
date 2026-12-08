"""Protocol adapters for streaming AI and computer-vision responses."""

from aiperf.protocols.cv import (
    CVExecutionObservation,
    CVMetricProfile,
    CVObservation,
    CVSummary,
    resolve_cv_observation,
    summarize_cv,
)
from aiperf.protocols.generation import (
    GenerationProfile,
    GenerationResult,
    GenerationTracker,
    OutputTokenMetric,
)
from aiperf.protocols.sse import SSEDecoder, SSEEvent

__all__ = [
    "CVExecutionObservation",
    "CVMetricProfile",
    "CVObservation",
    "CVSummary",
    "GenerationProfile",
    "GenerationResult",
    "GenerationTracker",
    "OutputTokenMetric",
    "SSEDecoder",
    "SSEEvent",
    "resolve_cv_observation",
    "summarize_cv",
]

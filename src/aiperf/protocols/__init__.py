"""Protocol adapters for streaming AI and computer-vision responses."""

from aiperf.protocols.cv import CVObservation, CVSummary, summarize_cv
from aiperf.protocols.generation import (
    GenerationProfile,
    GenerationResult,
    GenerationTracker,
    OutputTokenMetric,
)
from aiperf.protocols.sse import SSEDecoder, SSEEvent

__all__ = [
    "CVObservation",
    "CVSummary",
    "GenerationProfile",
    "GenerationResult",
    "GenerationTracker",
    "OutputTokenMetric",
    "SSEDecoder",
    "SSEEvent",
    "summarize_cv",
]

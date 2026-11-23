"""Validated dataset reader value models."""

from dataclasses import dataclass
from enum import Enum
import re


class DatasetFormat(str, Enum):
    CSV = "csv"
    JSON = "json"
    JSONL = "jsonl"


class UnmappedFieldPolicy(str, Enum):
    REJECT = "reject"
    IGNORE = "ignore"


@dataclass(frozen=True, slots=True)
class DatasetCase:
    """One ordered case; frozen fields prevent rebinding, not nested JSON mutation."""

    case_id: str
    ordinal: int
    values: dict[str, object]
    component_id: object | None
    scenario_id: object | None
    payload: object | None
    expected: object | None
    source: object | None
    metadata: object | None
    asset_refs: object | None
    input_paths: object | None
    provenance: dict[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.case_id, str) or not self.case_id.strip():
            raise ValueError("case_id must be a nonempty string")
        if isinstance(self.ordinal, bool) or not isinstance(self.ordinal, int) or self.ordinal < 1:
            raise ValueError("ordinal must be a positive integer")
        if not isinstance(self.values, dict):
            raise ValueError("values must be a dictionary")
        if not isinstance(self.provenance, dict):
            raise ValueError("provenance must be a dictionary")


@dataclass(frozen=True, slots=True)
class DatasetReaderOptions:
    """Explicit policies for blank records and local attachment fields."""

    skip_blank_rows: bool = False
    attachment_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.skip_blank_rows) is not bool:
            raise ValueError("skip_blank_rows must be a boolean")
        if not isinstance(self.attachment_fields, tuple):
            raise ValueError("attachment_fields must be a tuple")
        if any(not isinstance(field, str) or not field.strip() for field in self.attachment_fields):
            raise ValueError("attachment field names must be nonempty strings")
        if len(self.attachment_fields) != len(set(self.attachment_fields)):
            raise ValueError("attachment field names must be unique")


def parse_json_pointer(pointer: str) -> tuple[str, ...]:
    """Parse a strict RFC 6901 pointer, including its empty root pointer."""

    if not isinstance(pointer, str):
        raise TypeError("JSON pointer must be a string")
    if pointer == "":
        return ()
    if not pointer.startswith("/"):
        raise ValueError("JSON pointer must be empty or start with '/'")
    segments: list[str] = []
    for encoded in pointer[1:].split("/"):
        if re.search(r"~(?![01])", encoded):
            raise ValueError("JSON pointer contains an invalid escape")
        segments.append(encoded.replace("~1", "/").replace("~0", "~"))
    return tuple(segments)


_MAPPING_CASE_TARGETS = frozenset(
    {
        "case_id",
        "component_id",
        "scenario_id",
        "payload",
        "expected",
        "source",
        "metadata",
        "asset_refs",
        "input_paths",
    }
)


@dataclass(frozen=True, slots=True)
class DatasetFieldMapping:
    """Map one explicit source JSON Pointer to one case field or value key."""

    source_pointer: str
    target_pointer: str
    required: bool = True

    def __post_init__(self) -> None:
        parse_json_pointer(self.source_pointer)
        target = parse_json_pointer(self.target_pointer)
        if len(target) == 1 and target[0] in _MAPPING_CASE_TARGETS:
            pass
        elif len(target) == 2 and target[0] == "values" and target[1]:
            pass
        else:
            raise ValueError("target_pointer must select a case field or one values key")
        if type(self.required) is not bool:
            raise ValueError("required must be a boolean")
        if target == ("case_id",) and not self.required:
            raise ValueError("case_id mappings must be required")


@dataclass(frozen=True, slots=True)
class DatasetMapping:
    """An explicit projection from source fields to case fields."""

    source_format: DatasetFormat
    fields: tuple[DatasetFieldMapping, ...]
    unmapped_policy: UnmappedFieldPolicy = UnmappedFieldPolicy.REJECT

    def __post_init__(self) -> None:
        if not isinstance(self.source_format, DatasetFormat):
            raise TypeError("source_format must be a DatasetFormat")
        if not isinstance(self.unmapped_policy, UnmappedFieldPolicy):
            raise TypeError("unmapped_policy must be an UnmappedFieldPolicy")
        if not isinstance(self.fields, tuple) or not self.fields:
            raise ValueError("fields must be a nonempty tuple")
        if any(not isinstance(item, DatasetFieldMapping) for item in self.fields):
            raise TypeError("fields must contain DatasetFieldMapping values")
        targets = tuple(parse_json_pointer(item.target_pointer) for item in self.fields)
        if len(targets) != len(set(targets)):
            raise ValueError("target fields must be unique")
        sources = tuple(parse_json_pointer(item.source_pointer) for item in self.fields)
        if len(sources) != len(set(sources)):
            raise ValueError("source fields must be unique")


@dataclass(frozen=True, slots=True)
class DatasetFieldObservation:
    """Observed facts about one top-level field in a bounded preview sample."""

    path: str
    observed_types: tuple[str, ...]
    present_count: int
    null_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.path, str):
            raise ValueError("path must be a string")
        if not isinstance(self.observed_types, tuple):
            raise ValueError("observed_types must be a tuple")
        allowed_types = {"string", "number", "boolean", "null", "object", "array"}
        if any(value not in allowed_types for value in self.observed_types):
            raise ValueError("observed_types contains an unsupported type")
        if len(self.observed_types) != len(set(self.observed_types)):
            raise ValueError("observed_types must be unique")
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (self.present_count, self.null_count)):
            raise ValueError("observation counts must be nonnegative integers")
        if self.null_count > self.present_count:
            raise ValueError("null_count cannot exceed present_count")


@dataclass(frozen=True, slots=True)
class DatasetPreview:
    """A bounded sample and source-field observations; never a full import result."""

    source_format: DatasetFormat
    sample_limit: int
    sampled_cases: tuple[DatasetCase, ...]
    has_more: bool
    fields: tuple[DatasetFieldObservation, ...]
    unmapped_fields: tuple[str, ...] = ()
    total_count: int | None = None
    source_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source_format, DatasetFormat):
            raise TypeError("source_format must be a DatasetFormat")
        if isinstance(self.sample_limit, bool) or not isinstance(self.sample_limit, int) or self.sample_limit < 1:
            raise ValueError("sample_limit must be a positive integer")
        if not isinstance(self.sampled_cases, tuple) or len(self.sampled_cases) > self.sample_limit:
            raise ValueError("sampled_cases must be a tuple within sample_limit")
        if any(not isinstance(case, DatasetCase) for case in self.sampled_cases):
            raise ValueError("sampled_cases must contain DatasetCase values")
        if type(self.has_more) is not bool:
            raise ValueError("has_more must be a boolean")
        if self.has_more and len(self.sampled_cases) < self.sample_limit:
            raise ValueError("has_more requires a full sample")
        if not isinstance(self.fields, tuple) or any(
            not isinstance(field, DatasetFieldObservation) for field in self.fields
        ):
            raise ValueError("fields must be a tuple of DatasetFieldObservation")
        if not isinstance(self.unmapped_fields, tuple) or any(
            not isinstance(path, str) or not path for path in self.unmapped_fields
        ):
            raise ValueError("unmapped_fields must contain nonempty strings")
        if self.total_count is not None or self.source_sha256 is not None:
            raise ValueError("preview cannot claim a total count or source hash")

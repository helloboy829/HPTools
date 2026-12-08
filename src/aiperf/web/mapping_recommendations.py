"""Explainable, conservative workflow field-mapping recommendations."""

import re
import unicodedata

from aiperf.application.serialization import sensitive
from aiperf.datasets.models import parse_json_pointer
from aiperf.requests import BodyKind
from aiperf.workflows import WorkflowSpec


def _type_name(value: object) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) in (int, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "unknown"


def _pointer_escape(value: object) -> str:
    return str(value).replace("~", "~0").replace("/", "~1")


def _pointer_name(pointer: str) -> str:
    segments = parse_json_pointer(pointer)
    return segments[-1] if segments else ""


def _normalized_name(value: str) -> str:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in value if character.isalnum())


def _name_match(source: str, target: str) -> tuple[float, str] | None:
    source_normalized = _normalized_name(source)
    target_normalized = _normalized_name(target)
    if not source_normalized or not target_normalized:
        return None
    if source_normalized == target_normalized:
        return 1.0, "exact_name"

    def tokens(value: str) -> set[str]:
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
        spaced = unicodedata.normalize("NFKC", spaced)
        return {
            "".join(character for character in part.casefold() if character.isalnum())
            for part in re.split(r"[^\w]+|_+", spaced, flags=re.UNICODE)
            if part
        }

    source_tokens = tokens(source)
    target_tokens = tokens(target)
    shared = len(source_tokens & target_tokens)
    if shared and shared == min(len(source_tokens), len(target_tokens)):
        return 0.8, "name_segment"
    if min(len(source_normalized), len(target_normalized)) >= 3 and (
        source_normalized in target_normalized or target_normalized in source_normalized
    ):
        return 0.75, "name_contains"
    return None


def _flatten(value: object, pointer: str):
    if isinstance(value, dict):
        for key, item in value.items():
            if not sensitive(str(key)):
                yield from _flatten(item, f"{pointer}/{_pointer_escape(key)}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _flatten(item, f"{pointer}/{index}")
    elif pointer:
        yield pointer, value


def _dataset_sources(cases) -> list[dict]:
    sample_cases = list(cases[:5])
    types_by_pointer: dict[str, set[str]] = {}
    counts_by_pointer: dict[str, int] = {}
    for case in sample_cases:
        present = set()
        for pointer, value in _flatten(case.values, "/values"):
            present.add(pointer)
            types_by_pointer.setdefault(pointer, set()).add(_type_name(value))
        for pointer in present:
            counts_by_pointer[pointer] = counts_by_pointer.get(pointer, 0) + 1
    result = []
    for pointer, types in types_by_pointer.items():
        if (
            counts_by_pointer.get(pointer) != len(sample_cases)
            or len(types) != 1
            or "null" in types
            or "unknown" in types
        ):
            continue
        result.append(
            {
                "name": _pointer_name(pointer),
                "type": next(iter(types)),
                "source": f"dataset:{pointer}",
                "source_label": f"数据集 · {pointer}",
            }
        )
    return result


def _response_sources(workflow: WorkflowSpec, step_id: str) -> list[dict]:
    steps = workflow.request.steps
    target_index = next(i for i, step in enumerate(steps) if step.step_id == step_id)
    order = {step.step_id: i for i, step in enumerate(steps)}
    result = []
    for extraction in workflow.extractions:
        source_is_sensitive = sensitive(extraction.name)
        if extraction.source == "header":
            source_is_sensitive = source_is_sensitive or sensitive(
                extraction.header_name or ""
            )
        else:
            source_is_sensitive = source_is_sensitive or any(
                sensitive(segment) for segment in parse_json_pointer(extraction.pointer)
            )
        if order[extraction.step_id] >= target_index or source_is_sensitive:
            continue
        result.append(
            {
                "name": extraction.name,
                "type": "number"
                if extraction.value_type == "integer"
                else extraction.value_type,
                "source": f"response:{extraction.step_id}:{extraction.name}",
                "source_label": f"步骤 {extraction.step_id} · {extraction.name}",
            }
        )
    return result


def _json_targets(value: object, pointer: str = ""):
    if isinstance(value, dict):
        for key, item in value.items():
            if not sensitive(str(key)):
                yield from _json_targets(item, f"{pointer}/{_pointer_escape(key)}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _json_targets(item, f"{pointer}/{index}")
    elif pointer:
        yield {
            "name": _pointer_name(pointer),
            "type": _type_name(value),
            "target_kind": "json_body",
            "target_pointer": pointer,
            "target_index": None,
        }


def _targets(step) -> list[dict]:
    result = []
    for index, item in enumerate(step.query):
        if not item.sensitive and not sensitive(item.name):
            result.append(
                {
                    "name": item.name,
                    "type": "string",
                    "target_kind": "query",
                    "target_pointer": "",
                    "target_index": index,
                }
            )
    for index, item in enumerate(step.headers):
        if not item.sensitive and not sensitive(item.name):
            result.append(
                {
                    "name": item.name,
                    "type": "string",
                    "target_kind": "header",
                    "target_pointer": "",
                    "target_index": index,
                }
            )
    if step.body.kind is BodyKind.JSON:
        result.extend(_json_targets(step.body.value))
    elif step.body.kind is BodyKind.FORM and isinstance(step.body.value, tuple):
        for index, pair in enumerate(step.body.value):
            if len(pair) == 2 and not sensitive(pair[0]):
                result.append(
                    {
                        "name": pair[0],
                        "type": "string",
                        "target_kind": "form",
                        "target_pointer": "",
                        "target_index": index,
                    }
                )
    elif step.body.kind is BodyKind.MULTIPART:
        for index, part in enumerate(step.body.parts):
            if not part.is_file and not sensitive(part.name):
                result.append(
                    {
                        "name": part.name,
                        "type": "string",
                        "target_kind": "multipart",
                        "target_pointer": "",
                        "target_index": index,
                    }
                )
    elif step.body.kind in {BodyKind.TEXT, BodyKind.BINARY}:
        result.append(
            {
                "name": step.body.kind.value,
                "type": "string",
                "target_kind": step.body.kind.value,
                "target_pointer": "",
                "target_index": None,
            }
        )
    return result


def _compatible(source_type: str, target_type: str) -> bool:
    if source_type in {"any", "unknown"} or target_type in {"null", "unknown"}:
        return True
    return source_type == target_type


def recommend_workflow_bindings(
    workflow: WorkflowSpec, step_id: str, dataset_cases
) -> list[dict]:
    """Return non-binding suggestions; callers must require explicit adoption."""
    step = next(item for item in workflow.request.steps if item.step_id == step_id)
    bound_targets = {
        (binding.target_kind, binding.target_pointer, binding.target_index)
        for binding in workflow.bindings
        if binding.step_id == step_id
    }
    sources = _dataset_sources(dataset_cases) + _response_sources(workflow, step_id)
    recommendations = []
    for target in _targets(step):
        target_key = (
            target["target_kind"],
            target["target_pointer"],
            target["target_index"],
        )
        if target_key in bound_targets:
            continue
        candidates = []
        for source in sources:
            match = _name_match(source["name"], target["name"])
            if match is None or not _compatible(source["type"], target["type"]):
                continue
            score, match_kind = match
            candidates.append((score, source, match_kind))
        candidates.sort(key=lambda item: (-item[0], item[1]["source"]))
        if not candidates:
            continue
        if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.1:
            continue
        score, source, match_kind = candidates[0]
        type_is_known = source["type"] not in {"any", "unknown"} and target[
            "type"
        ] not in {"null", "unknown"}
        type_matches = type_is_known and source["type"] == target["type"]
        high = score == 1.0 and type_matches
        if not type_is_known:
            reason = "来源或目标类型无法从配置确认；请人工复核并完成任务校验。"
        elif match_kind == "exact_name":
            reason = f"规范化字段名完全匹配，来源与目标类型均为 {target['type']}。"
        elif match_kind == "name_segment":
            reason = f"字段名包含相同片段且类型兼容（{target['type']}）；请人工复核。"
        else:
            reason = f"字段名存在包含关系且类型兼容（{target['type']}）；请人工复核。"
        recommendations.append(
            {
                **target,
                "source": source["source"],
                "source_label": source["source_label"],
                "match": match_kind,
                "confidence": "high" if high else "review",
                "reason": reason,
            }
        )
    return recommendations[:128]

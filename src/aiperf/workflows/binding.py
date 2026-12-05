"""Strict RFC 6901 lookup and typed request binding, without template mutation."""

from copy import deepcopy
from dataclasses import fields, replace
import json
import re

from aiperf.datasets.models import DatasetCase, parse_json_pointer
from aiperf.requests import NameValue, RequestBody, RequestStep
from aiperf.workflows.models import StepBinding, WorkflowError


def select(document: object, pointer: str) -> object:
    current = document
    for segment in parse_json_pointer(pointer):
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        elif (
            isinstance(current, list)
            and re.fullmatch(r"0|[1-9][0-9]*", segment)
            and int(segment) < len(current)
        ):
            current = current[int(segment)]
        else:
            raise WorkflowError("BINDING_ERROR", "pointer_value_missing")
    return deepcopy(current)


def assign(document: object, pointer: str, value: object) -> object:
    path = parse_json_pointer(pointer)
    if not path:
        return deepcopy(value)
    parent = document
    for segment in path[:-1]:
        if isinstance(parent, dict) and segment in parent:
            parent = parent[segment]
        elif (
            isinstance(parent, list)
            and re.fullmatch(r"0|[1-9][0-9]*", segment)
            and int(segment) < len(parent)
        ):
            parent = parent[int(segment)]
        else:
            raise WorkflowError("BINDING_ERROR", "target_parent_missing")
    segment = path[-1]
    if isinstance(parent, dict) and segment in parent:
        parent[segment] = deepcopy(value)
    elif (
        isinstance(parent, list)
        and re.fullmatch(r"0|[1-9][0-9]*", segment)
        and int(segment) < len(parent)
    ):
        parent[int(segment)] = deepcopy(value)
    else:
        raise WorkflowError("BINDING_ERROR", "target_value_missing")
    return document


def bind_step(
    step: RequestStep,
    bindings: tuple[StepBinding, ...],
    case: DatasetCase,
    extracted: dict[str, dict[str, object]],
) -> RequestStep:
    result = deepcopy(step)
    document = {item.name: getattr(case, item.name) for item in fields(case)}
    for binding in bindings:
        if binding.step_id != step.step_id:
            continue
        if binding.source_step is None:
            source = document
        else:
            try:
                source = extracted[binding.source_step][binding.source_name]
            except KeyError:
                raise WorkflowError("BINDING_ERROR", "step_value_unavailable") from None
        value = select(source, binding.source_pointer)
        if binding.encoding == "json_string":
            try:
                value = json.dumps(
                    value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                )
            except (TypeError, ValueError, RecursionError):
                raise WorkflowError(
                    "BINDING_ERROR", "value_not_json_serializable"
                ) from None
        kind = binding.target_kind
        if kind != "json_body" and not isinstance(value, str):
            raise WorkflowError("BINDING_ERROR", "string_target_requires_string")
        if kind == "json_body":
            result = replace(
                result,
                body=RequestBody(
                    result.body.kind,
                    assign(result.body.value, binding.target_pointer, value),
                ),
            )
        elif kind in {"text", "binary"}:
            result = replace(result, body=RequestBody(result.body.kind, value))
        elif kind in {"query", "header"}:
            items = list(result.query if kind == "query" else result.headers)
            original = items[binding.target_index]
            items[binding.target_index] = NameValue(
                original.name, value, original.sensitive
            )
            result = replace(
                result, **{"query" if kind == "query" else "headers": tuple(items)}
            )
        elif kind == "form":
            items = list(result.body.value)
            name, _ = items[binding.target_index]
            items[binding.target_index] = (name, value)
            result = replace(result, body=RequestBody(result.body.kind, tuple(items)))
        else:
            parts = list(result.body.parts)
            parts[binding.target_index] = replace(
                parts[binding.target_index], value=value
            )
            result = replace(
                result, body=RequestBody(result.body.kind, parts=tuple(parts))
            )
    return result

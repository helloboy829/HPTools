"""Safe local snapshots and strict, versioned workflow configuration decoding."""

import re
from dataclasses import asdict
from urllib.parse import parse_qsl, urlsplit

from aiperf.datasets.models import DatasetCase
from aiperf.requests import (
    BodyKind,
    MultipartPart,
    NameValue,
    RequestBody,
    RequestSpec,
    RequestStep,
)
from aiperf.security.redaction import redact_fields
from aiperf.workflows import (
    JsonResponseCheck,
    ResponseExtraction,
    StepBinding,
    StepPolicy,
    WorkflowSpec,
)

_COUNT_FIELDS = {
    "maxtokens",
    "mintokens",
    "maxnewtokens",
    "minnewtokens",
    "maxcompletiontokens",
    "maxoutputtokens",
    "minoutputtokens",
    "prompttokens",
    "completiontokens",
    "inputtokens",
    "outputtokens",
    "totaltokens",
    "tokencount",
    "tokenlimit",
}
_REF = re.compile(r"\{\{secrets\.[A-Za-z_][A-Za-z0-9_]*\}\}")


def sensitive(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", name.casefold())
    return (
        normalized not in _COUNT_FIELDS
        and redact_fields({name: "probe"})[name] != "probe"
    )


def assert_no_literal_credentials(value: object) -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            if not isinstance(name, str):
                raise ValueError("JSON keys must be strings")
            if (
                sensitive(name)
                and item not in (None, "")
                and (not isinstance(item, str) or not _REF.fullmatch(item))
            ):
                raise ValueError("credential fields must use secret references")
            assert_no_literal_credentials(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            assert_no_literal_credentials(item)


def workflow_document(spec: WorkflowSpec) -> dict:
    result = asdict(spec)
    for policy in result["policies"]:
        # Preserve the serialized form of preexisting jobs and Run snapshots.
        if policy["response_check"] is None:
            del policy["response_check"]
    for step in result["request"]["steps"]:
        if isinstance(step["body"]["value"], bytes):
            raise ValueError(
                "local JSON configuration requires text for binary body values"
            )
        for pair in (*step["headers"], *step["query"]):
            if (pair["sensitive"] or sensitive(pair["name"])) and not _REF.fullmatch(
                pair["value"]
            ):
                raise ValueError(
                    "credential header/query values must use secret references"
                )
        for part in step["body"]["parts"]:
            if (
                sensitive(part["name"])
                and not part["is_file"]
                and not _REF.fullmatch(part["value"])
            ):
                raise ValueError("credential parts must use secret references")
        if step["body"]["kind"] == BodyKind.FORM:
            for name, value in step["body"]["value"]:
                if sensitive(name) and not _REF.fullmatch(value):
                    raise ValueError(
                        "credential form values must use secret references"
                    )
        parts = urlsplit(step["url"])
        if (
            parts.username is not None
            or parts.password is not None
            or any(sensitive(name) for name, _ in parse_qsl(parts.query))
        ):
            raise ValueError(
                "URL credentials must be moved to explicit secret references"
            )
        assert_no_literal_credentials(step["body"]["value"])
    return result


def sanitized_request(step: RequestStep) -> dict:
    result = asdict(step)
    # Keep business token counters. Treat all marked HTTP fields separately.
    for kind in ("headers", "query"):
        for pair in result[kind]:
            if pair["sensitive"] or sensitive(pair["name"]):
                pair["value"] = "[REDACTED]"
    if step.body.kind is BodyKind.FORM:
        result["body"]["value"] = [
            (name, "[REDACTED]" if sensitive(name) else value)
            for name, value in step.body.value
        ]
    for part in result["body"]["parts"]:
        if sensitive(part["name"]) and not part["is_file"]:
            part["value"] = "[REDACTED]"

    def clean(value):
        if isinstance(value, dict):
            return {
                key: "[REDACTED]" if sensitive(key) else clean(item)
                for key, item in value.items()
            }
        if isinstance(value, (tuple, list)):
            return [clean(item) for item in value]
        if isinstance(value, bytes):
            import base64

            return {
                "encoding": "base64",
                "data": base64.b64encode(value).decode("ascii"),
            }
        return value

    result["body"]["value"] = clean(result["body"]["value"])
    return result


def case_document(case: DatasetCase) -> dict:
    document = asdict(case)
    assert_no_literal_credentials(document)
    return document


def only_keys(document: dict, allowed: set[str]) -> None:
    if not isinstance(document, dict) or set(document) - allowed:
        raise ValueError("unknown or invalid configuration fields")


def decode_workflow(document: dict) -> WorkflowSpec:
    only_keys(document, {"request", "bindings", "extractions", "policies"})
    only_keys(document["request"], {"steps"})
    steps = []
    for data in document["request"]["steps"]:
        only_keys(
            data,
            {
                "step_id",
                "name",
                "method",
                "url",
                "query",
                "headers",
                "body",
                "timeout_seconds",
            },
        )
        item = dict(data)
        for field in ("query", "headers"):
            item[field] = tuple(NameValue(**value) for value in item.get(field, []))
        body = dict(item.get("body", {"kind": "none"}))
        only_keys(body, {"kind", "value", "parts"})
        body["kind"] = BodyKind(body["kind"])
        body["parts"] = tuple(MultipartPart(**part) for part in body.get("parts", []))
        if body["kind"] is BodyKind.FORM:
            body["value"] = tuple(tuple(pair) for pair in body.get("value", []))
        item["body"] = RequestBody(**body)
        steps.append(RequestStep(**item))
    return WorkflowSpec(
        RequestSpec(tuple(steps)),
        tuple(StepBinding(**item) for item in document.get("bindings", [])),
        tuple(ResponseExtraction(**item) for item in document.get("extractions", [])),
        tuple(decode_policy(item) for item in document.get("policies", [])),
    )


def decode_policy(item: dict) -> StepPolicy:
    only_keys(item, {"step_id", "allowed_statuses", "response_check"})
    response_check = None
    if "response_check" in item:
        document = item["response_check"]
        only_keys(document, {"pointer", "equals"})
        response_check = JsonResponseCheck(**document)
    return StepPolicy(
        item["step_id"],
        tuple(item.get("allowed_statuses", range(200, 300))),
        response_check,
    )

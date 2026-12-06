"""Import and validate bounded JSON request datasets for the local web editor."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from aiperf.application.serialization import case_document, sanitized_request, sensitive
from aiperf.datasets import DatasetFormat, DatasetImportError, iter_dataset_cases
from aiperf.datasets.models import parse_json_pointer
from aiperf.requests import BodyKind, RequestStep
from aiperf.workflows import StepBinding, WorkflowError, WorkflowSpec
from aiperf.workflows.binding import bind_step, select
from aiperf.workflows.models import identifier

from .execution import LocalJobError

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_BATCH_INPUT = 13 * 1024 * 1024  # JSON escaping can use up to six bytes per byte.
MAX_CASES = 5_000
PREVIEW_CASES = 3
PREVIEW_BYTES = 16 * 1024
Pointer = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^/")]


class BodyMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Pointer
    target: Pointer


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    format: Literal["csv", "json", "jsonl"]
    text: Annotated[str, Field(min_length=1, max_length=MAX_SOURCE_BYTES, repr=False)]
    mappings: Annotated[list[BodyMapping], Field(max_length=32)] = Field(
        default_factory=list
    )


def error(code: str, message: str) -> LocalJobError:
    return LocalJobError(422, code, message)


def rejects_credentials(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            sensitive(key) or rejects_credentials(item) for key, item in value.items()
        )
    if isinstance(value, list):
        return any(rejects_credentials(item) for item in value)
    return isinstance(value, str) and "{{secrets." in value


def has_template_markers(value: object) -> bool:
    # Bound JSON goes through the same template checks as the fixed draft body.
    if isinstance(value, dict):
        return any(
            "{{" in key or "}}" in key or has_template_markers(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(has_template_markers(item) for item in value)
    return isinstance(value, str) and "{{" in value


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def compatible(original: object, value: object) -> bool:
    return (
        original is None
        or type(original) is type(value)
        or (type(original) in (int, float) and type(value) in (int, float))
    )


def batch_bindings(batch: BatchInput, workflow: WorkflowSpec, step: RequestStep):
    try:
        bindings = tuple(
            StepBinding(step.step_id, "/values" + item.source, "json_body", item.target)
            for item in batch.mappings
        )
        validated = WorkflowSpec(workflow.request, bindings)
        originals = [select(step.body.value, item.target) for item in batch.mappings]
        for item, original in zip(batch.mappings, originals, strict=True):
            if any(
                sensitive(key) for key in parse_json_pointer(item.target)
            ) or rejects_credentials(original):
                raise ValueError("mapping may not replace credentials")
    except (ValueError, TypeError, WorkflowError, RecursionError):
        raise error(
            "INVALID_BATCH_MAPPING",
            "请检查目标路径。目标须已存在、互不重叠，且不能替换凭据。",
        ) from None
    return validated.bindings, originals


def prepare_batch(
    batch: BatchInput, workflow: WorkflowSpec, *, preview: bool
) -> tuple[tuple[StepBinding, ...], list[str], dict]:
    step = workflow.request.steps[0]
    if step.body.kind is not BodyKind.JSON:
        raise error("JSON_BODY_REQUIRED", "页面批量绑定需要单步骤 JSON 请求。")
    if not preview and not batch.mappings:
        raise error("BATCH_MAPPING_REQUIRED", "保存批量任务前请至少添加一条字段映射。")
    bindings, originals = batch_bindings(batch, workflow, step)
    try:
        raw = batch.text.encode("utf-8")
        if len(raw) > MAX_SOURCE_BYTES:
            raise LocalJobError(413, "DATASET_TOO_LARGE", "数据文件超出 2 MiB 上限。")
        with TemporaryDirectory(prefix="aiperf-input-") as temporary:
            source = Path(temporary) / f"dataset.{batch.format}"
            source.write_bytes(raw)
            rows, result = normalize(
                source, DatasetFormat(batch.format), step, bindings, originals, preview
            )
            return bindings, rows, result
    except DatasetImportError as exc:
        row = exc.details.get("row")
        location = f"第 {row} 行或项" if isinstance(row, int) else "数据文件"
        raise error(
            "INVALID_BATCH_DATASET",
            f"{location}格式无效，请检查编码、内容及重复用例 ID。",
        ) from None
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise error(
            "INVALID_BATCH_DATASET", "数据文件无效，请检查 UTF-8 编码和数据格式。"
        ) from None
    except OSError:
        raise LocalJobError(
            503, "BATCH_READ_FAILED", "无法读取本机临时数据文件。"
        ) from None


def normalize(source, file_format, step, bindings, originals, preview):
    rows = []
    fields: dict[str, None] = {}
    samples = []
    for case in iter_dataset_cases(source, file_format):
        if len(rows) == MAX_CASES:
            raise error("TOO_MANY_BATCH_CASES", "批量任务最多支持 5,000 条用例。")
        row_number = case.ordinal
        try:
            identifier(case.case_id)
            document = case_document(case)
            if rejects_credentials(document) or case.input_paths or case.asset_refs:
                raise ValueError("credential or attachment data")
            record = {key: document[key] for key in ("case_id", "values", "expected")}
            row = encode(record)
            row.encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            raise error(
                "INVALID_BATCH_CASE",
                f"第 {row_number} 条用例无效。请使用字母、数字、下划线或连字符作为 ID，并检查凭据和附件字段。",
            ) from None
        for index, (binding, original) in enumerate(
            zip(bindings, originals, strict=True), 1
        ):
            try:
                value = select(
                    case.values, binding.source_pointer.removeprefix("/values")
                )
            except (WorkflowError, ValueError):
                raise error(
                    "BATCH_SOURCE_MISSING",
                    f"第 {row_number} 条用例缺少映射 {index} 的来源字段。",
                ) from None
            if not compatible(original, value):
                raise error(
                    "BATCH_TYPE_MISMATCH",
                    f"第 {row_number} 条用例的映射 {index} 与目标 JSON 类型不一致。",
                )
            if has_template_markers(value):
                raise error(
                    "BATCH_UNRESOLVED_TEMPLATE",
                    f"第 {row_number} 条用例的映射 {index} 包含保留的模板标记，请检查来源字段。",
                )
        rows.append(row)
        if preview:
            for key in case.values:
                if len(fields) < 256:
                    pointer = "/" + key.replace("~", "~0").replace("/", "~1")
                    if len(pointer) <= 512:
                        fields[pointer] = None
            if bindings and len(samples) < PREVIEW_CASES:
                request = bind_step(step, bindings, case, {})
                body = sanitized_request(request)["body"]["value"]
                source_text = json.dumps(
                    body, ensure_ascii=False, indent=2, allow_nan=False
                )
                truncated = len(source_text.encode("utf-8")) > PREVIEW_BYTES
                samples.append(
                    {
                        "case_id": case.case_id,
                        "body_source": None if truncated else source_text,
                    }
                )
    if not rows:
        raise error("EMPTY_BATCH", "数据文件至少需要一条用例。")
    return rows, {"case_count": len(rows), "fields": list(fields), "samples": samples}

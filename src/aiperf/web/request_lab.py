"""Loopback request drafting, single HTTP trials and local job creation."""

import asyncio
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, TypeVar
from uuid import uuid4

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, ValidationError
from starlette.requests import ClientDisconnect

from aiperf.application.local_job import validate_job
from aiperf.application.serialization import (
    decode_workflow,
    sanitized_request,
    sensitive,
    workflow_document,
)
from aiperf.assets import AssetRecord, AssetStore
from aiperf.datasets import DatasetCatalog, iter_dataset_cases
from aiperf.datasets.models import parse_json_pointer
from aiperf.errors import AIperfError
from aiperf.protocols import CVMetricProfile
from aiperf.protocols.cv import resolve_cv_observation
from aiperf.requests import CurlImportError, parse_curl, parse_curl_document
from aiperf.transport import (
    AiohttpTransport,
    TargetPolicy,
    TransportError,
    TransportLimits,
)
from aiperf.transport.models import checked_url
from aiperf.transport.render import prepare_request
from aiperf.workflows.binding import bind_step, select

from .execution import LocalJobError
from .mapping_recommendations import recommend_workflow_bindings
from .request_batch import BatchInput, prepare_batch

MAX_INPUT = 256 * 1024
PREVIEW_LIMIT = 64 * 1024
RESPONSE_LIMIT = 4 * 1024 * 1024
SECRET_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,127}"
SECRET_REF = re.compile(r"\{\{secrets\.(" + SECRET_NAME + r")\}\}")
BodyText = Annotated[str, Field(max_length=65536)]
FieldName = Annotated[str, Field(min_length=1, max_length=256)]
Timeout = Annotated[int, Field(ge=1, le=120)]
Model = TypeVar("Model", bound=BaseModel)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class CurlInput(StrictModel):
    command: Annotated[str, Field(min_length=1, max_length=65536, repr=False)]


class CurlDocumentInput(StrictModel):
    document: Annotated[str, Field(min_length=1, max_length=262144, repr=False)]


class Pair(StrictModel):
    name: FieldName
    value: Annotated[BodyText, Field(repr=False)]
    sensitive: bool = False


class Part(StrictModel):
    name: FieldName
    value: Annotated[BodyText, Field(repr=False)]
    is_file: bool = False
    filename: FieldName | None = None


class Body(StrictModel):
    kind: Literal["none", "json", "form", "multipart", "text", "binary"]
    value: Annotated[JsonValue, Field(repr=False)] = None
    parts: Annotated[list[Part], Field(max_length=128, repr=False)] = Field(
        default_factory=list
    )


class Draft(StrictModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    url: Annotated[str, Field(min_length=1, max_length=8192, repr=False)]
    headers: Annotated[list[Pair], Field(max_length=128, repr=False)] = Field(
        default_factory=list
    )
    query: Annotated[list[Pair], Field(max_length=128, repr=False)] = Field(
        default_factory=list
    )
    body: Body


class DraftInput(StrictModel):
    draft: Draft
    timeout_seconds: Timeout = 30


class AuthorizedDraft(DraftInput):
    origin: Annotated[str, Field(min_length=1, max_length=8192)]
    authorized: bool


class TrialInput(AuthorizedDraft):
    credentials: Annotated[
        dict[Annotated[str, Field(pattern=f"^{SECRET_NAME}$")], SecretStr],
        Field(max_length=32, repr=False),
    ] = Field(default_factory=dict)


class BatchPreviewInput(DraftInput):
    batch: BatchInput


class ResponseCheckInput(StrictModel):
    pointer: Annotated[str, Field(min_length=1, max_length=512, pattern=r"^/")]
    equals: Annotated[str, Field(min_length=1, max_length=128)]


class RetryInput(StrictModel):
    max_attempts: Annotated[int, Field(ge=1, le=100)] = 1
    delay_seconds: Annotated[float, Field(ge=0, le=86400)] = 0
    max_delay_seconds: Annotated[float, Field(ge=0, le=86400)] = 0
    backoff: Literal["fixed", "exponential"] = "fixed"
    retryable_conditions: Annotated[list[str], Field(max_length=32)] = Field(
        default_factory=list
    )
    replay_from_start: bool = False


class ManagedAssetInput(StrictModel):
    asset_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size_bytes: Annotated[int, Field(ge=0)]
    safe_name: Annotated[str, Field(min_length=1, max_length=255)]
    storage_ref: Annotated[str, Field(min_length=1, max_length=128)]


class WorkflowPreviewInput(StrictModel):
    dataset_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    step_id: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")]
    case_id: Annotated[str | None, Field(max_length=128)] = None
    workflow: dict


class StreamingProfileInput(StrictModel):
    model_id: Annotated[str | None, Field(max_length=256)] = None
    content_event_types: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=32)
    ] = Field(default_factory=lambda: ["message", "token", "content", "delta"])
    finish_event_types: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=32)
    ] = Field(default_factory=lambda: ["done", "finish", "completed"])
    error_event_types: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=32)
    ] = Field(default_factory=lambda: ["error"])
    usage_event_types: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=32)
    ] = Field(default_factory=lambda: ["usage"])
    text_pointer: Annotated[str, Field(max_length=2048)] = ""
    usage_pointer: Annotated[str | None, Field(max_length=2048)] = None
    finish_pointer: Annotated[str | None, Field(max_length=2048)] = None
    finish_values: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=32)
    ] = Field(default_factory=list)
    one_token_per_content_event: bool = False
    max_event_bytes: Annotated[int, Field(ge=1, le=4 * 1024 * 1024)] = 1024 * 1024


class CVProfileInput(StrictModel):
    images_pointer: Annotated[
        str | None, Field(max_length=512, pattern=r"^/values/.+")
    ] = None
    frames_pointer: Annotated[
        str | None, Field(max_length=512, pattern=r"^/values/.+")
    ] = None
    pixels_pointer: Annotated[
        str | None, Field(max_length=512, pattern=r"^/values/.+")
    ] = None
    width_pointer: Annotated[
        str | None, Field(max_length=512, pattern=r"^/values/.+")
    ] = None
    height_pointer: Annotated[
        str | None, Field(max_length=512, pattern=r"^/values/.+")
    ] = None
    input_bytes_pointer: Annotated[
        str | None, Field(max_length=512, pattern=r"^/values/.+")
    ] = None


class WorkflowJobInput(StrictModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    test_kind: Literal["effect", "performance"]
    dataset_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    workflow: dict
    streaming_profiles: dict[str, StreamingProfileInput] = Field(default_factory=dict)
    cv_profiles: dict[str, CVProfileInput] = Field(default_factory=dict)
    allowed_origins: Annotated[list[str], Field(min_length=1, max_length=16)]
    authorized: bool
    base_url: Annotated[str, Field(max_length=8192)] | None = None
    timeout_seconds: Timeout = 30
    concurrency: Annotated[int, Field(ge=1, le=100)] = 1
    request_count: Annotated[int, Field(ge=1, le=100000)] | None = None
    duration_seconds: Annotated[int, Field(ge=1, le=86400)] | None = None
    retry: RetryInput = Field(default_factory=RetryInput)
    measurement_scope: Literal["end_to_end", "call_only"] = "end_to_end"
    call_only_start_step: Annotated[str, Field(min_length=1, max_length=128)] | None = (
        None
    )
    remote_ids_reusable: bool = False
    prepared_ttl_seconds: Annotated[float, Field(gt=0, le=86400)] | None = None
    managed_assets: Annotated[list[ManagedAssetInput], Field(max_length=128)] = Field(
        default_factory=list
    )


class JobInput(AuthorizedDraft):
    test_kind: Literal["effect", "performance"]
    concurrency: Annotated[int, Field(ge=1, le=100)] = 1
    request_count: Annotated[int, Field(ge=1, le=100000)] | None = None
    duration_seconds: Annotated[int, Field(ge=1, le=86400)] | None = None

    batch: BatchInput | None = None
    response_check: ResponseCheckInput | None = None


async def read_payload(
    request: Request, model: type[Model], *, max_input: int = MAX_INPUT
) -> Model:
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        raise LocalJobError(415, "JSON_REQUIRED", "请提交 JSON 请求。")
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > max_input:
                raise LocalJobError(413, "DRAFT_TOO_LARGE", "提交的数据超出请求上限。")
            data.extend(chunk)
        return model.model_validate_json(data)
    except (ValidationError, ClientDisconnect, RecursionError):
        raise LocalJobError(
            422, "INVALID_PARAMETERS", "请检查请求字段、正文格式和参数范围。"
        ) from None


def url_origin(url: str) -> str:
    scheme, hostname, port = checked_url(url)
    host = f"[{hostname}]" if ":" in hostname else hostname
    suffix = "" if (scheme, port) in {("http", 80), ("https", 443)} else f":{port}"
    return f"{scheme}://{host}{suffix}"


def invalid_draft() -> LocalJobError:
    return LocalJobError(
        422,
        "INVALID_REQUEST_DRAFT",
        "请检查 HTTP(S) 地址、请求体及标头。凭据字段应使用 {{secrets.NAME}} 引用。",
    )


def import_curl(payload: CurlInput) -> dict:
    try:
        result = parse_curl(payload.command)
        step = asdict(result.request.steps[0])
        draft = {
            key: step[key] for key in ("method", "url", "headers", "query", "body")
        }
        # Make all arrays JSON-shaped and reject nonfinite or invalid Unicode input.
        raw = json.dumps(draft, ensure_ascii=False, allow_nan=False).encode("utf-8")
        parsed = Draft.model_validate_json(raw)
        return {
            "draft": parsed.model_dump(),
            "body_source": json.dumps(parsed.body.value, ensure_ascii=False, indent=2),
            "credential_refs": sorted(
                set(result.credential_refs) | credential_names(parsed)
            ),
            "redirect_requested": result.redirect_requested,
            "file_binding_required": any(part.is_file for part in parsed.body.parts),
            "warnings": list(result.warnings),
        }
    except (CurlImportError, TransportError, ValueError, RecursionError):
        raise LocalJobError(
            422,
            "CURL_IMPORT_REJECTED",
            "无法解析这条 cURL。请使用单条 POSIX / 浏览器 Copy as cURL (bash) 命令，检查引号和选项。",
        ) from None


def import_curl_document(payload: CurlDocumentInput) -> dict:
    items = []
    try:
        candidates = parse_curl_document(payload.document)
        for candidate in candidates:
            item = {
                "source_start_line": candidate.source_start_line,
                "source_end_line": candidate.source_end_line,
                "status": candidate.status,
                "error_code": candidate.error_code,
            }
            if candidate.result is not None:
                result = candidate.result
                step = asdict(result.request.steps[0])
                draft_data = {
                    key: step[key]
                    for key in ("method", "url", "headers", "query", "body")
                }
                raw = json.dumps(
                    draft_data, ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
                draft = Draft.model_validate_json(raw)
                item.update(
                    draft=draft.model_dump(),
                    body_source=json.dumps(
                        draft.body.value, ensure_ascii=False, indent=2
                    ),
                    credential_refs=sorted(
                        set(result.credential_refs) | credential_names(draft)
                    ),
                    redirect_requested=result.redirect_requested,
                    file_binding_required=any(
                        part.is_file for part in draft.body.parts
                    ),
                    warnings=list(result.warnings),
                )
            items.append(item)
    except (ValueError, TypeError, RecursionError):
        raise LocalJobError(
            422,
            "CURL_DOCUMENT_INVALID",
            "无法识别该文档结构。请提供包含单独 cURL 命令的文本。",
        ) from None
    return {"items": items}


def credential_names(draft: Draft) -> set[str]:
    def visit(value):
        if isinstance(value, str):
            yield from (match.group(1) for match in SECRET_REF.finditer(value))
        elif isinstance(value, dict):
            for item in value.values():
                yield from visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from visit(item)

    return set(visit(draft.model_dump(exclude={"url", "method"})))


def checked_draft(payload: DraftInput):
    if isinstance(payload, AuthorizedDraft) and not payload.authorized:
        raise LocalJobError(422, "AUTHORIZATION_REQUIRED", "请先确认有权请求该目标。")
    if any(part.is_file for part in payload.draft.body.parts):
        raise LocalJobError(
            422, "FILE_BINDING_REQUIRED", "附件需通过受管理的任务配置绑定。"
        )
    try:
        draft = payload.draft.model_dump()
        actual_origin = url_origin(draft["url"])
        if isinstance(payload, AuthorizedDraft) and actual_origin != payload.origin:
            raise LocalJobError(409, "TARGET_CHANGED", "目标地址已变化，请重新确认。")
        if "?" in draft["url"]:
            raise ValueError("url query fields must be entered separately")
        body = draft["body"]
        if body["kind"] == "multipart" and body["value"] is not None:
            raise ValueError("multipart value is managed by parts")
        if body["kind"] in {"text", "binary"} and not isinstance(body["value"], str):
            raise ValueError("text body must be a string")
        if body["kind"] == "form" and (
            not isinstance(body["value"], list)
            or any(
                not isinstance(pair, list)
                or len(pair) != 2
                or any(not isinstance(item, str) for item in pair)
                for pair in body["value"]
            )
        ):
            raise ValueError("form value must be a list of pairs")
        draft.update(
            step_id="request-1",
            name="请求调试",
            timeout_seconds=payload.timeout_seconds,
        )
        workflow = decode_workflow({"request": {"steps": [draft]}})
        document = workflow_document(workflow)
        # Validate that the draft is JSON-encodable before any network or disk I/O.
        serialized = json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2)
        if len(serialized.encode("utf-8")) > MAX_INPUT:
            raise LocalJobError(413, "DRAFT_TOO_LARGE", "请求草稿超出 256 KiB 上限。")
        names = credential_names(payload.draft)
        if len(names) > 32:
            raise ValueError("too many credentials")
        policy = TargetPolicy((actual_origin,), True)
        prepare_request(
            workflow.request.steps[0],
            target_policy=policy,
            secrets=dict.fromkeys(names, "placeholder"),
        )
        return workflow.request.steps[0], document, policy, names
    except (TransportError, ValueError, TypeError, RecursionError):
        raise invalid_draft() from None


def limits(timeout: int, connections: int = 1) -> TransportLimits:
    return TransportLimits(
        min(timeout, 5), timeout, PREVIEW_LIMIT, RESPONSE_LIMIT, connections
    )


def redact_json(value, redact_text: Callable[[str], str]):
    if isinstance(value, dict):
        return {
            redact_text(key): "[REDACTED]"
            if sensitive(key)
            else redact_json(item, redact_text)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_json(item, redact_text) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    source = json.dumps(value, allow_nan=False)
    return "[REDACTED]" if redact_text(source) != source else value


def response_preview(facts, literals: tuple[bytes, ...]) -> tuple[str, str | None]:
    if facts.body_truncated:
        return "over_preview_limit", None
    if not facts.body:
        return "empty", None
    matcher = (
        re.compile(
            "|".join(
                re.escape(item.decode("utf-8"))
                for item in sorted(literals, key=len, reverse=True)
            )
        )
        if literals
        else None
    )

    def redact_text(value: str) -> str:
        return matcher.sub("[REDACTED]", value) if matcher else value

    try:
        text = facts.body.decode("utf-8")
        if "\x00" in text:
            return "unavailable", None
        is_json = any(
            key.lower() == "content-type" and ("/json" in value or "+json" in value)
            for key, value in facts.headers
        ) or text.lstrip().startswith(("{", "["))
        if is_json:
            # Decode before matching credentials so alternate JSON escapes are covered.
            value = json.loads(text)
            text = json.dumps(
                redact_json(value, redact_text),
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
            )
        else:
            text = redact_text(text)
        preview_size = len(text.encode("utf-8"))
    except (ValueError, RecursionError):
        return "unavailable", None
    if preview_size > PREVIEW_LIMIT:
        return "over_preview_limit", None
    return "available", text


class RequestLab:
    def __init__(self, workspace: Path, run_active: Callable[[], bool]):
        self.workspace = workspace.resolve()
        self.jobs = self.workspace / "jobs"
        self.run_active = run_active
        self.trial_active = False

    async def trial(self, payload: TrialInput) -> dict:
        if self.trial_active or self.run_active():
            raise LocalJobError(409, "LOCAL_RUN_BUSY", "请等待当前测试或调试请求结束。")
        step, _, policy, names = checked_draft(payload)
        credentials = {
            key: value.get_secret_value() for key, value in payload.credentials.items()
        }
        if names != set(credentials) or any(
            not 1 <= len(value) <= 4096 for value in credentials.values()
        ):
            raise LocalJobError(
                422,
                "CREDENTIALS_REQUIRED",
                "请填写草稿引用的全部凭据，单项最多 4096 字符。",
            )
        self.trial_active = True
        try:
            async with AiohttpTransport(
                target_policy=policy,
                limits=limits(payload.timeout_seconds),
                secrets=credentials,
            ) as transport:
                facts = await transport.send(step)
                state, preview = response_preview(
                    facts, transport.capture_secret_literals()
                )
                return {
                    "http_status": facts.http_status,
                    "elapsed_ms": facts.elapsed_ms,
                    "received_bytes": facts.received_bytes,
                    "response_complete": facts.response_complete,
                    "preview_state": state,
                    "body_text": preview,
                    "error_code": None,
                }
        except TransportError as exc:
            details = exc.details or {}
            return {
                "http_status": details.get("http_status"),
                "elapsed_ms": details.get("elapsed_ms"),
                "received_bytes": details.get("received_bytes", 0),
                "response_complete": False,
                "preview_state": "unavailable",
                "body_text": None,
                "error_code": exc.code,
            }
        finally:
            self.trial_active = False

    async def preview_batch(self, payload: BatchPreviewInput) -> dict:
        _, workflow, _, _ = checked_draft(payload)
        _, _, result = await asyncio.to_thread(
            prepare_batch, payload.batch, decode_workflow(workflow), preview=True
        )
        return result

    async def save(self, payload: JobInput) -> dict:
        _, workflow, policy, names = checked_draft(payload)
        count, duration = payload.request_count, payload.duration_seconds
        if (
            payload.test_kind == "effect"
            and (count is not None or duration is not None or payload.concurrency != 1)
        ) or (
            payload.test_kind == "performance"
            and ((count is None) == (duration is None))
        ):
            raise LocalJobError(
                422,
                "INVALID_JOB_SETTINGS",
                "请检查测试模式与停止条件。",
            )
        rows = ['{"case_id":"case-001","values":{}}']
        if payload.batch is not None:
            bindings, rows, _ = await asyncio.to_thread(
                prepare_batch, payload.batch, decode_workflow(workflow), preview=False
            )
            workflow["bindings"] = [asdict(binding) for binding in bindings]
        if payload.response_check is not None:
            if payload.test_kind != "effect":
                raise LocalJobError(
                    422, "INVALID_JOB_SETTINGS", "业务状态规则适用于效果任务。"
                )
            workflow["policies"] = [
                {
                    "step_id": "request-1",
                    "response_check": payload.response_check.model_dump(),
                }
            ]
        run_id = f"request-{payload.test_kind}-{uuid4().hex}"
        filename = f"{run_id}.json"
        dataset = f"{run_id}.cases.jsonl"
        environment = {name: f"AIPERF_SECRET_{name}" for name in sorted(names)}
        job = {
            "format": "aiperf-local/1",
            "test_kind": payload.test_kind,
            "run_id": run_id,
            "dataset": {"path": dataset, "format": "jsonl", "max_cases": len(rows)},
            "workflow": workflow,
            "target": {
                "allowed_origins": list(policy.allowed_origins),
                "authorization_acknowledged": True,
            },
            "limits": asdict(limits(payload.timeout_seconds, payload.concurrency)),
            "credential_env": environment,
        }
        if payload.test_kind == "effect":
            if payload.response_check is not None:
                # The rule needs complete JSON, independently of the trial preview.
                job["limits"]["max_response_cache_bytes"] = RESPONSE_LIMIT
            job["effect"] = {
                "retry": {},
                "transaction_timeout_seconds": payload.timeout_seconds,
                "capture_limit_bytes": RESPONSE_LIMIT,
                "max_capture_bytes": min(
                    256 * 1024 * 1024, 2 * RESPONSE_LIMIT * len(rows)
                ),
            }
        else:
            job["performance"] = {
                "concurrency": payload.concurrency,
                "transaction_timeout_seconds": payload.timeout_seconds,
                "drain_timeout_seconds": payload.timeout_seconds,
                "request_count": count,
                "duration_seconds": duration,
            }
        try:
            validate_job(job)
        except (ValueError, TypeError):
            raise LocalJobError(
                422, "INVALID_JOB_SETTINGS", "请检查任务参数和业务状态规则。"
            ) from None
        try:
            await asyncio.to_thread(self._publish, filename, dataset, job, rows)
        except (OSError, RuntimeError):
            raise LocalJobError(
                503, "JOB_SAVE_FAILED", "无法写入工作区任务目录，请检查目录和权限。"
            ) from None
        return {
            "file": filename,
            "run_id": run_id,
            "credential_env": environment,
            "case_count": len(rows),
        }

    def preview_workflow(self, payload: WorkflowPreviewInput) -> dict:
        try:
            workflow = decode_workflow(payload.workflow)
            record = DatasetCatalog(self.workspace / "datasets").get(payload.dataset_id)
            source = DatasetCatalog(self.workspace / "datasets").read_source(
                payload.dataset_id
            )
            with TemporaryDirectory(prefix="workflow-preview-") as temporary:
                root = Path(temporary).resolve()
                path = root / ("source." + record.source_format.value)
                path.write_bytes(source)
                sample_cases = []
                case = None
                for item in iter_dataset_cases(
                    path, record.source_format, dataset_root=root
                ):
                    if len(sample_cases) < 5:
                        sample_cases.append(item)
                    if case is None and (
                        payload.case_id is None or item.case_id == payload.case_id
                    ):
                        case = item
                    if case is not None and len(sample_cases) >= 5:
                        break
            if case is None:
                raise KeyError("selected dataset case is unavailable")
            step = next(
                (
                    item
                    for item in workflow.request.steps
                    if item.step_id == payload.step_id
                ),
                None,
            )
            if step is None:
                raise KeyError("selected workflow step is unavailable")
            dataset_bindings = tuple(
                item
                for item in workflow.bindings
                if item.step_id == step.step_id and item.source_step is None
            )
            bound = bind_step(step, dataset_bindings, case, {})
            unresolved = [
                {
                    "source_step": binding.source_step,
                    "source_name": binding.source_name,
                    "target_kind": binding.target_kind,
                    "target_pointer": binding.target_pointer,
                    "target_index": binding.target_index,
                }
                for binding in workflow.bindings
                if binding.step_id == step.step_id and binding.source_step is not None
            ]
            return {
                "case_id": case.case_id,
                "step_id": step.step_id,
                "request": sanitized_request(bound),
                "unresolved_response_bindings": unresolved,
                "recommendations": recommend_workflow_bindings(
                    workflow, step.step_id, sample_cases
                ),
                "network_sent": False,
            }
        except KeyError:
            raise LocalJobError(
                404, "WORKFLOW_PREVIEW_NOT_FOUND", "没有找到所选的用例或步骤。"
            ) from None
        except (ValueError, TypeError, AIperfError, RecursionError):
            raise LocalJobError(
                422,
                "WORKFLOW_PREVIEW_INVALID",
                "无法渲染此步骤，请检查绑定和请求正文。",
            ) from None

    async def save_workflow(self, payload: WorkflowJobInput) -> dict:
        if self.trial_active or self.run_active():
            raise LocalJobError(409, "LOCAL_RUN_BUSY", "请等待当前测试或调试请求结束。")
        if payload.authorized is not True:
            raise LocalJobError(
                422, "AUTHORIZATION_REQUIRED", "保存前请确认有权测试所列目标。"
            )
        try:
            workflow = decode_workflow(payload.workflow)
            steps_by_id = {step.step_id: step for step in workflow.request.steps}
            if not set(payload.cv_profiles).issubset(steps_by_id):
                raise ValueError("CV profiles must reference an existing workflow step")
            if payload.cv_profiles and payload.test_kind != "performance":
                raise ValueError("CV metrics are available only for performance runs")
            cv_profiles = {
                step_id: CVMetricProfile.from_document(
                    value.model_dump(exclude_none=True)
                )
                for step_id, value in payload.cv_profiles.items()
            }
            for binding in workflow.bindings:
                step = steps_by_id[binding.step_id]
                if binding.target_kind == "json_body":
                    if any(
                        sensitive(segment)
                        for segment in parse_json_pointer(binding.target_pointer)
                    ):
                        raise ValueError(
                            "dataset bindings cannot set credential fields"
                        )
                    continue
                targets = {
                    "query": step.query,
                    "header": step.headers,
                    "form": step.body.value if step.body.kind.value == "form" else (),
                    "multipart": step.body.parts,
                }
                values = targets.get(binding.target_kind)
                if (
                    values is None
                    or binding.target_index is None
                    or binding.target_index >= len(values)
                ):
                    continue
                target = values[binding.target_index]
                target_name = (
                    target.name if binding.target_kind != "form" else target[0]
                )
                if sensitive(target_name):
                    raise ValueError("dataset bindings cannot set credential fields")
            workflow_source = workflow_document(workflow)
            step_ids = {step.step_id for step in workflow.request.steps}
            if not set(payload.streaming_profiles).issubset(step_ids):
                raise ValueError("streaming profiles must reference workflow steps")
            if payload.test_kind != "performance" and payload.streaming_profiles:
                raise ValueError(
                    "streaming metrics are currently supported for performance runs"
                )
            catalog = DatasetCatalog(self.workspace / "datasets")
            record = catalog.get(payload.dataset_id)
            catalog.read_source(record.dataset_id)
            target_policy = TargetPolicy(tuple(payload.allowed_origins), True)
            if payload.base_url is not None:
                target_policy.check(payload.base_url)
            for step in workflow.request.steps:
                if "://" in step.url:
                    target_policy.check(step.url)
                elif payload.base_url is None:
                    raise ValueError(
                        "relative request URLs require an explicit base_url"
                    )
            assets = [
                AssetRecord(**item.model_dump()) for item in payload.managed_assets
            ]
            asset_ids = {asset.asset_id for asset in assets}
            if len(asset_ids) != len(assets):
                raise ValueError("managed asset IDs must be unique")
            indexed_file_bindings = {
                (binding.step_id, binding.target_index)
                for binding in workflow.bindings
                if binding.target_kind == "multipart"
            }
            for step in workflow.request.steps:
                for part_index, part in enumerate(step.body.parts):
                    if (
                        part.is_file
                        and (step.step_id, part_index) not in indexed_file_bindings
                        and part.value not in asset_ids
                    ):
                        raise ValueError(
                            "file parts must reference an uploaded managed asset"
                        )

            def validate_dataset_file_bindings() -> None:
                source_bytes = catalog.read_source(record.dataset_id)
                with TemporaryDirectory(prefix="workflow-dataset-check-") as temporary:
                    dataset_root = Path(temporary).resolve()
                    dataset_path = dataset_root / (
                        "source." + record.source_format.value
                    )
                    dataset_path.write_bytes(source_bytes)
                    parts_by_step = {
                        step.step_id: step.body.parts for step in workflow.request.steps
                    }
                    for case in iter_dataset_cases(
                        dataset_path,
                        record.source_format,
                        dataset_root=dataset_root,
                    ):
                        for cv_profile in cv_profiles.values():
                            resolve_cv_observation(case, cv_profile)
                        case_document = {"case_id": case.case_id, "values": case.values}
                        for binding in workflow.bindings:
                            if binding.target_kind != "multipart":
                                continue
                            part = parts_by_step[binding.step_id][binding.target_index]
                            if not part.is_file:
                                continue
                            referenced = select(case_document, binding.source_pointer)
                            values = (
                                referenced
                                if isinstance(referenced, list)
                                else [referenced]
                            )
                            if any(
                                not isinstance(value, str) or value not in asset_ids
                                for value in values
                            ):
                                raise ValueError(
                                    "dataset file bindings must reference uploaded managed assets"
                                )

            def verify_assets() -> None:
                store = AssetStore(self.workspace / "assets")
                for asset in assets:
                    store.verify(asset)

            await asyncio.to_thread(validate_dataset_file_bindings)
            await asyncio.to_thread(verify_assets)
            secret_names = sorted(
                set(SECRET_REF.findall(json.dumps(workflow_source, ensure_ascii=False)))
            )
            if len(secret_names) > 32:
                raise ValueError("too many credential references")
            environment = {name: f"AIPERF_SECRET_{name}" for name in secret_names}
            run_id = f"workflow-{payload.test_kind}-{uuid4().hex}"
            filename = f"{run_id}.json"
            job = {
                "format": "aiperf-local/1",
                "name": payload.name.strip(),
                "test_kind": payload.test_kind,
                "run_id": run_id,
                "dataset": {
                    "dataset_id": record.dataset_id,
                    "format": record.source_format.value,
                    "max_cases": record.case_count,
                },
                "workflow": workflow_source,
                "cv_profiles": {
                    step_id: asdict(profile) for step_id, profile in cv_profiles.items()
                },
                "streaming_profiles": {
                    key: value.model_dump()
                    for key, value in payload.streaming_profiles.items()
                },
                "target": {
                    "allowed_origins": list(payload.allowed_origins),
                    "authorization_acknowledged": True,
                    "base_url": payload.base_url,
                },
                "limits": asdict(limits(payload.timeout_seconds, payload.concurrency)),
                "credential_env": environment,
                "managed_assets": [asdict(asset) for asset in assets],
            }
            if payload.test_kind == "effect":
                if (
                    payload.request_count is not None
                    or payload.duration_seconds is not None
                ):
                    raise ValueError("effect runs traverse the dataset once")
                retry = payload.retry.model_dump()
                retry["retryable_conditions"] = tuple(retry["retryable_conditions"])
                job["effect"] = {
                    "retry": retry,
                    "transaction_timeout_seconds": payload.timeout_seconds,
                    "capture_limit_bytes": RESPONSE_LIMIT,
                    "concurrency": payload.concurrency,
                    "max_capture_bytes": min(
                        256 * 1024 * 1024,
                        2 * RESPONSE_LIMIT * record.case_count,
                    ),
                }
            else:
                if payload.retry.max_attempts != 1:
                    raise ValueError("performance execution cannot retry")
                job["performance"] = {
                    "concurrency": payload.concurrency,
                    "transaction_timeout_seconds": payload.timeout_seconds,
                    "drain_timeout_seconds": payload.timeout_seconds,
                    "request_count": payload.request_count,
                    "duration_seconds": payload.duration_seconds,
                    "measurement_scope": payload.measurement_scope,
                    "call_only_start_step": payload.call_only_start_step,
                    "remote_ids_reusable": payload.remote_ids_reusable,
                    "prepared_ttl_seconds": payload.prepared_ttl_seconds,
                }
            validate_job(job)
        except (ValueError, TypeError, KeyError, RecursionError, AIperfError):
            raise LocalJobError(
                422,
                "INVALID_WORKFLOW_JOB",
                "请检查工作流、数据集、授权目标、附件和执行策略。",
            ) from None
        await asyncio.to_thread(self._publish_job, filename, job)
        return {
            "file": filename,
            "name": payload.name.strip(),
            "run_id": run_id,
            "credential_env": environment,
            "case_count": record.case_count,
        }

    def _publish_job(self, filename: str, job: dict) -> None:
        self.jobs.mkdir(exist_ok=True)
        if self.jobs.is_symlink() or self.jobs.resolve() != self.jobs:
            raise OSError("invalid job directory")
        with TemporaryDirectory(prefix="workflow-draft-", dir=self.jobs) as temporary:
            stage = Path(temporary)
            (stage / filename).write_text(
                json.dumps(job, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(stage / filename, self.jobs / filename)

    def _publish(self, filename: str, dataset: str, job: dict, rows: list[str]) -> None:
        self.jobs.mkdir(exist_ok=True)
        if self.jobs.is_symlink() or self.jobs.resolve() != self.jobs:
            raise OSError("invalid job directory")
        with TemporaryDirectory(prefix="request-draft-", dir=self.jobs) as temporary:
            stage = Path(temporary)
            (stage / filename).write_text(
                json.dumps(job, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (stage / dataset).write_text("\n".join(rows) + "\n", encoding="utf-8")
            final_dataset = self.jobs / dataset
            os.replace(stage / dataset, final_dataset)
            try:
                os.replace(stage / filename, self.jobs / filename)
            except OSError:
                final_dataset.unlink(missing_ok=True)
                raise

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
    sensitive,
    workflow_document,
)
from aiperf.requests import CurlImportError, parse_curl
from aiperf.transport import (
    AiohttpTransport,
    TargetPolicy,
    TransportError,
    TransportLimits,
)
from aiperf.transport.models import checked_url
from aiperf.transport.render import prepare_request

from .execution import LocalJobError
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
        }
    except (CurlImportError, TransportError, ValueError, RecursionError):
        raise LocalJobError(
            422,
            "CURL_IMPORT_REJECTED",
            "无法解析这条 cURL。请使用单条 POSIX / 浏览器 Copy as cURL (bash) 命令，检查引号和选项。",
        ) from None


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
        self.jobs = workspace.resolve() / "jobs"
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

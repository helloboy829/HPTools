"""Same-origin Vue assets, execution controls and history for the local manager."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import (
    Depends,
    FastAPI,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi import Path as ApiPath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from aiperf.assets import AssetStore
from aiperf.errors import AIperfError
from aiperf.packages import PackageError, PackageLimits, export_task_package
from aiperf.persistence.run_store import RunStoreError

from .datasets import DatasetService
from .effect_details import case_detail, case_page
from .effect_exports import export_effect
from .execution import CONFIG_ERRORS, LocalJobError, LocalRuns
from .history import History
from .request_batch import MAX_BATCH_INPUT
from .request_lab import (
    BatchPreviewInput,
    CurlDocumentInput,
    CurlInput,
    JobInput,
    RequestLab,
    RetryInput,
    TrialInput,
    WorkflowJobInput,
    WorkflowPreviewInput,
    import_curl,
    import_curl_document,
    read_payload,
)
from .tokenizer_profiles import TokenizerProfileInput, TokenizerProfileService

DIST = Path(__file__).resolve().parent / "dist"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
DATASET_ID_PATTERN = r"^[0-9a-f]{32}$"
MAX_DATASET_UPLOAD_BYTES = 32 * 1024 * 1024
MAX_ASSET_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_CURL_DOCUMENT_BODY_BYTES = 1_600_000


DOWNLOAD_MEDIA = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "json": "application/json",
    "zip": "application/zip",
}
RunId = Annotated[str, ApiPath(pattern=ID_PATTERN, max_length=128)]


class TemporaryDownload(FileResponse):
    def __init__(self, path, media_type, temporary, slot):
        super().__init__(path, media_type=media_type, filename=path.name)
        self.temporary = temporary
        self.slot = slot

    async def __call__(self, scope, receive, send):
        try:
            # The server must finish reading the file before temporary cleanup.
            extensions = dict(scope.get("extensions", {}))
            extensions.pop("http.response.pathsend", None)
            await super().__call__({**scope, "extensions": extensions}, receive, send)
        finally:
            try:
                await asyncio.to_thread(self.temporary.cleanup)
            finally:
                self.slot.release()


def effect_error(exc: Exception) -> LocalJobError:
    if isinstance(exc, FileNotFoundError):
        return LocalJobError(404, "RUN_NOT_FOUND", "没有找到该运行记录。")
    code = getattr(exc, "code", None)
    messages = {
        "RUN_NOT_FINALIZED": (409, "运行日志尚未写入终态。"),
        "EFFECT_RUN_REQUIRED": (409, "效果明细仅适用于效果采集 Run。"),
        "CASE_NOT_FOUND": (404, "没有找到该用例。"),
        "ATTEMPT_NOT_FOUND": (404, "没有找到该尝试。"),
        "PACKAGE_LIMIT_EXCEEDED": (
            413,
            "超出页面导出上限，请缩小采集规模或使用 CLI 导出采集包。",
        ),
        "ARTIFACT_UNAVAILABLE": (
            409,
            "原始采集文件缺失或校验失败。可导出带状态标记的 Excel 或 JSON。",
        ),
    }
    if code in messages:
        status, message = messages[code]
        return LocalJobError(status, code, message)
    return LocalJobError(
        503, "EFFECT_DETAILS_UNAVAILABLE", "无法读取效果明细或生成下载文件。"
    )


EFFECT_READ_ERRORS = (
    RunStoreError,
    PackageError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
)


def error(status: int, code: str, message: str, *, headers=None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "request_id": str(uuid4())}},
        status_code=status,
        headers=headers,
    )


class RerunEffect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorized: StrictBool
    case_ids: (
        Annotated[
            list[Annotated[str, Field(min_length=1, max_length=256)]],
            Field(min_length=1, max_length=100000),
        ]
        | None
    ) = None
    retry: RetryInput | None = None


class ExportLocalJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: Annotated[str, Field(min_length=5, max_length=255)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    authorized: StrictBool


class StartLocalRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: Annotated[str, Field(min_length=5, max_length=255)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    action: Literal["start", "resume"]
    authorized: StrictBool


def require_same_origin(request: Request):
    if request.headers.get("origin") != f"http://{request.headers.get('host')}":
        raise LocalJobError(403, "ORIGIN_NOT_ALLOWED", "请从本机页面提交执行操作。")


def create_app(workspace: Path, *, dist: Path = DIST) -> FastAPI:
    history = History(workspace)
    local = LocalRuns(workspace)
    request_lab = RequestLab(workspace, lambda: local.task is not None)
    datasets = DatasetService(workspace)
    tokenizer_profiles = TokenizerProfileService(local.workspace)
    download_slot = BoundedSemaphore(1)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await local.close()

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        return error(422, "INVALID_PARAMETERS", "请求参数无效。")

    @app.exception_handler(HTTPException)
    async def http_error(_request, exc):
        return error(
            exc.status_code, "HTTP_ERROR", "该路径或方法不可用。", headers=exc.headers
        )

    @app.get("/api/v1/health")
    def health():
        return {"status": "ok"}

    @app.exception_handler(LocalJobError)
    async def local_job_error(_request, exc):
        return error(exc.status, exc.code, exc.message)

    def prepare(file: str):
        try:
            return local.prepare(file)
        except RunStoreError:
            raise LocalJobError(
                503, "RUN_UNAVAILABLE", "无法读取此配置关联的运行日志。"
            ) from None
        except (*CONFIG_ERRORS, AIperfError):
            raise LocalJobError(
                422, "LOCAL_CONFIG_ERROR", "配置无效，请检查格式、目标授权与执行参数。"
            ) from None

    async def receive_dataset_upload(
        request: Request, source_format: str
    ) -> tuple[TemporaryDirectory, Path]:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > MAX_DATASET_UPLOAD_BYTES:
                    raise LocalJobError(
                        413, "DATASET_TOO_LARGE", "数据文件超出 32 MiB 上限。"
                    )
            except ValueError:
                raise LocalJobError(
                    400, "INVALID_CONTENT_LENGTH", "上传长度无效。"
                ) from None
        temporary = None
        try:
            temporary_root = local.workspace / "temp"
            temporary_root.mkdir(parents=True, exist_ok=True)
            if (
                temporary_root.is_symlink()
                or temporary_root.resolve(strict=True) != temporary_root
            ):
                raise LocalJobError(503, "TEMP_PATH_INVALID", "本机临时目录不可用。")
            temporary = TemporaryDirectory(prefix="dataset-upload-", dir=temporary_root)
            path = Path(temporary.name) / ("source." + source_format)
            total = 0
            with path.open("wb") as target:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_DATASET_UPLOAD_BYTES:
                        raise LocalJobError(
                            413, "DATASET_TOO_LARGE", "数据文件超出 32 MiB 上限。"
                        )
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if total == 0:
                raise LocalJobError(422, "EMPTY_DATASET", "数据文件不能为空。")
            return temporary, path
        except LocalJobError:
            if temporary is not None:
                temporary.cleanup()
            raise
        except OSError:
            if temporary is not None:
                temporary.cleanup()
            raise LocalJobError(
                503, "DATASET_UPLOAD_FAILED", "无法暂存上传的数据文件。"
            ) from None
        except BaseException:
            if temporary is not None:
                temporary.cleanup()
            raise

    def dataset_call(operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except FileNotFoundError:
            raise LocalJobError(
                404, "DATASET_NOT_FOUND", "没有找到该数据集或版本。"
            ) from None
        except KeyError:
            raise LocalJobError(
                404, "DATASET_REVISION_NOT_FOUND", "没有找到该数据集版本。"
            ) from None
        except AIperfError as exc:
            raise LocalJobError(
                422, exc.code, "数据集校验失败，请检查文件内容和附件引用。"
            ) from None
        except (ValueError, TypeError, OSError):
            raise LocalJobError(
                422, "INVALID_DATASET", "数据集无效，请检查格式、内容和路径引用。"
            ) from None

    @app.post(
        "/api/v1/assets",
        status_code=201,
        dependencies=[Depends(require_same_origin)],
    )
    async def upload_managed_asset(
        request: Request,
        filename: Annotated[str, Query(min_length=1, max_length=255)] = "asset",
    ):
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > MAX_ASSET_UPLOAD_BYTES:
                    raise LocalJobError(
                        413, "ASSET_TOO_LARGE", "附件超出 64 MiB 上传上限。"
                    )
            except ValueError:
                raise LocalJobError(
                    400, "INVALID_CONTENT_LENGTH", "上传长度无效。"
                ) from None
        temporary_root = local.workspace / "temp"
        try:
            temporary_root.mkdir(parents=True, exist_ok=True)
            if (
                temporary_root.is_symlink()
                or temporary_root.resolve() != temporary_root
            ):
                raise LocalJobError(503, "TEMP_PATH_INVALID", "本机临时目录不可用。")
            with TemporaryFile(mode="w+b", dir=temporary_root) as spool:
                total = 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_ASSET_UPLOAD_BYTES:
                        raise LocalJobError(
                            413, "ASSET_TOO_LARGE", "附件超出 64 MiB 上传上限。"
                        )
                    spool.write(chunk)
                if total == 0:
                    raise LocalJobError(422, "EMPTY_ASSET", "附件文件不能为空。")
                spool.flush()
                os.fsync(spool.fileno())
                spool.seek(0)
                asset_store = AssetStore(local.workspace / "assets")
                operation = asyncio.create_task(
                    asyncio.to_thread(
                        asset_store.store,
                        spool,
                        filename=filename,
                        max_bytes=MAX_ASSET_UPLOAD_BYTES,
                    )
                )
                try:
                    record = await asyncio.shield(operation)
                except asyncio.CancelledError:
                    await operation
                    raise
                return {
                    "asset_id": record.asset_id,
                    "sha256": record.sha256,
                    "size_bytes": record.size_bytes,
                    "safe_name": record.safe_name,
                    "storage_ref": record.storage_ref,
                }
        except LocalJobError:
            raise
        except AIperfError as exc:
            raise LocalJobError(422, exc.code, "附件校验或保存失败。") from None
        except OSError:
            raise LocalJobError(
                503, "ASSET_UPLOAD_FAILED", "无法保存该附件。"
            ) from None

    @app.get("/api/v1/tokenizer-profiles")
    def list_tokenizer_profiles():
        return tokenizer_profiles.list()

    @app.post(
        "/api/v1/tokenizer-profiles",
        status_code=201,
        dependencies=[Depends(require_same_origin)],
    )
    def save_tokenizer_profile(payload: TokenizerProfileInput):
        return tokenizer_profiles.upsert(payload)

    @app.delete(
        "/api/v1/tokenizer-profiles/{profile_id}",
        status_code=204,
        dependencies=[Depends(require_same_origin)],
    )
    def delete_tokenizer_profile(
        profile_id: Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9._-]{1,128}$")],
    ):
        tokenizer_profiles.delete(profile_id)
        return Response(status_code=204)

    @app.get("/api/v1/datasets")
    def list_datasets(
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(pattern=DATASET_ID_PATTERN)] = None,
    ):
        try:
            items = sorted(datasets.list(), key=lambda item: item["dataset_id"])
            if cursor is not None:
                items = [item for item in items if item["dataset_id"] > cursor]
            page = items[: limit + 1]
            return {
                "items": page[:limit],
                "next_cursor": page[limit - 1]["dataset_id"]
                if len(page) > limit
                else None,
            }
        except (ValueError, OSError, KeyError, TypeError):
            return error(503, "DATASETS_UNAVAILABLE", "暂时无法读取数据集目录。")

    @app.post("/api/v1/datasets/preview", dependencies=[Depends(require_same_origin)])
    async def preview_dataset_source(
        request: Request,
        source_format: Annotated[Literal["csv", "json", "jsonl"], Query()],
    ):
        temporary, source_path = await receive_dataset_upload(request, source_format)
        try:
            return await asyncio.to_thread(
                dataset_call, datasets.preview_path, source_format, source_path
            )
        finally:
            await asyncio.to_thread(temporary.cleanup)

    @app.post(
        "/api/v1/datasets",
        status_code=201,
        dependencies=[Depends(require_same_origin)],
    )
    async def create_dataset(
        request: Request,
        name: Annotated[str, Query(min_length=1, max_length=200)],
        source_format: Annotated[Literal["csv", "json", "jsonl"], Query()],
    ):
        temporary, source_path = await receive_dataset_upload(request, source_format)
        try:
            return await asyncio.to_thread(
                dataset_call,
                datasets.create_from_path,
                name,
                source_format,
                source_path,
            )
        finally:
            await asyncio.to_thread(temporary.cleanup)

    @app.get("/api/v1/datasets/{dataset_id}")
    def get_dataset(dataset_id: Annotated[str, ApiPath(pattern=DATASET_ID_PATTERN)]):
        return dataset_call(datasets.get, dataset_id)

    @app.put(
        "/api/v1/datasets/{dataset_id}",
        dependencies=[Depends(require_same_origin)],
    )
    async def update_dataset(
        dataset_id: Annotated[str, ApiPath(pattern=DATASET_ID_PATTERN)],
        request: Request,
        source_format: Annotated[Literal["csv", "json", "jsonl"], Query()],
        save_revision: Annotated[bool, Query()] = False,
        name: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    ):
        temporary, source_path = await receive_dataset_upload(request, source_format)
        try:
            return await asyncio.to_thread(
                dataset_call,
                datasets.update_from_path,
                dataset_id,
                source_format,
                source_path,
                save_revision=save_revision,
                name=name,
            )
        finally:
            await asyncio.to_thread(temporary.cleanup)

    @app.get("/api/v1/datasets/{dataset_id}/preview")
    def preview_saved_dataset(
        dataset_id: Annotated[str, ApiPath(pattern=DATASET_ID_PATTERN)],
        revision_id: Annotated[str | None, Query(pattern=DATASET_ID_PATTERN)] = None,
    ):
        return dataset_call(datasets.preview_saved, dataset_id, revision_id)

    @app.get("/api/v1/datasets/{dataset_id}/source")
    def get_dataset_source(
        dataset_id: Annotated[str, ApiPath(pattern=DATASET_ID_PATTERN)],
        revision_id: Annotated[str | None, Query(pattern=DATASET_ID_PATTERN)] = None,
    ):
        source = dataset_call(datasets.source, dataset_id, revision_id)
        return Response(source, media_type="application/octet-stream")

    @app.get("/api/v1/local-jobs")
    def jobs():
        try:
            return {"items": local.catalog()}
        except OSError:
            return error(503, "JOBS_UNAVAILABLE", "暂时无法读取本机配置目录。")

    @app.get("/api/v1/local-jobs/preview")
    def preview(file: Annotated[str, Query(min_length=5, max_length=255)]):
        return prepare(file).facts

    @app.post(
        "/api/v1/local-jobs/export",
        dependencies=[Depends(require_same_origin)],
    )
    async def export_local_job(request: Request):
        payload = await read_payload(request, ExportLocalJob, max_input=4096)
        if not payload.authorized:
            raise LocalJobError(
                422, "AUTHORIZATION_REQUIRED", "请确认有权将任务及附件导出供离线执行。"
            )
        job = await asyncio.to_thread(prepare, payload.file)
        if job.facts["sha256"] != payload.sha256:
            raise LocalJobError(409, "JOB_CHANGED", "配置已变化，请刷新后重新导出。")
        if not download_slot.acquire(blocking=False):
            raise LocalJobError(409, "EXPORT_BUSY", "另一个下载正在生成，请稍后重试。")
        temporary = None
        try:
            temporary_root = local.workspace / "temp"
            temporary_root.mkdir(parents=True, exist_ok=True)
            if (
                temporary_root.is_symlink()
                or temporary_root.resolve(strict=True) != temporary_root
            ):
                raise LocalJobError(503, "TEMP_PATH_INVALID", "本机临时目录不可用。")
            temporary = TemporaryDirectory(prefix="task-export-", dir=temporary_root)
            path = Path(temporary.name) / f"{job.facts['run_id']}.aiperf-task.zip"
            limits = PackageLimits(20_000, 64 << 20, 512 << 20, 520 << 20, 100)
            export = asyncio.create_task(
                asyncio.to_thread(
                    export_task_package,
                    job.path,
                    local.workspace,
                    path,
                    limits,
                    minimum_worker_version="0.1.0",
                    document=job.document,
                )
            )
            try:
                await asyncio.shield(export)
            except asyncio.CancelledError:
                await export
                raise
            except PackageError as exc:
                if exc.code == "PACKAGE_LIMIT_EXCEEDED":
                    raise LocalJobError(
                        413, "PACKAGE_LIMIT_EXCEEDED", "任务包超出本机页面导出上限。"
                    ) from None
                raise LocalJobError(
                    422,
                    "TASK_EXPORT_FAILED",
                    "无法生成任务包，请检查配置、数据和附件。",
                ) from None
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                raise LocalJobError(
                    422,
                    "TASK_EXPORT_FAILED",
                    "无法生成任务包，请检查配置、数据和附件。",
                ) from None
            download = TemporaryDownload(
                path, "application/zip", temporary, download_slot
            )
            temporary = None
            return download
        except BaseException:
            if temporary is not None:
                await asyncio.to_thread(temporary.cleanup)
            download_slot.release()
            raise

    @app.get("/api/v1/local-execution")
    async def current_execution():
        return {"execution": local.state}

    @app.post(
        "/api/v1/local-runs",
        status_code=202,
        dependencies=[Depends(require_same_origin)],
    )
    async def start_run(payload: StartLocalRun):
        if not payload.authorized:
            return error(
                422, "AUTHORIZATION_REQUIRED", "启动前请确认有权测试所列目标。"
            )
        job = await asyncio.to_thread(prepare, payload.file)
        if request_lab.trial_active:
            raise LocalJobError(409, "LOCAL_RUN_BUSY", "请等待当前调试请求结束。")
        return local.start(job, payload.sha256, payload.action)

    @app.post(
        "/api/v1/runs/{run_id}/rerun",
        status_code=201,
        dependencies=[Depends(require_same_origin)],
    )
    async def create_effect_rerun(run_id: RunId, payload: RerunEffect):
        if not payload.authorized:
            return error(
                422, "AUTHORIZATION_REQUIRED", "请确认仍有权对父 Run 目标执行重跑。"
            )
        if local.task is not None or request_lab.trial_active:
            raise LocalJobError(
                409, "LOCAL_RUN_BUSY", "请等待当前本机测试或请求调试结束。"
            )
        retry = payload.retry.model_dump() if payload.retry is not None else None
        try:
            filename = await asyncio.to_thread(
                local.create_effect_rerun,
                run_id,
                payload.case_ids,
                retry,
            )
            job = await asyncio.to_thread(prepare, filename)
        except FileNotFoundError:
            raise LocalJobError(404, "RUN_NOT_FOUND", "没有找到父效果 Run。") from None
        except (*CONFIG_ERRORS, AIperfError):
            raise LocalJobError(
                422,
                "RERUN_NOT_AVAILABLE",
                "无法根据此 Run 创建子任务，请检查数据快照、凭据配置和重跑范围。",
            ) from None
        return {
            "file": filename,
            "run_id": job.facts["run_id"],
            "parent_run_id": run_id,
            "name": job.facts.get("name", filename),
            "case_count": job.facts.get("case_count"),
            "allowed_origins": job.facts["allowed_origins"],
            "concurrency": job.facts.get("concurrency"),
            "max_attempts": job.facts.get("max_attempts"),
        }

    @app.post(
        "/api/v1/local-runs/{execution_id}/stop",
        status_code=202,
        dependencies=[Depends(require_same_origin)],
    )
    async def stop_run(
        execution_id: Annotated[str, ApiPath(pattern=r"^[0-9a-f]{32}$")],
    ):
        return local.stop(execution_id)

    @app.post(
        "/api/v1/requests/parse-curl-document",
        dependencies=[Depends(require_same_origin)],
    )
    async def parse_request_curl_document(request: Request):
        payload = await read_payload(
            request, CurlDocumentInput, max_input=MAX_CURL_DOCUMENT_BODY_BYTES
        )
        return import_curl_document(payload)

    @app.post(
        "/api/v1/requests/parse-curl", dependencies=[Depends(require_same_origin)]
    )
    async def parse_request_curl(request: Request):
        payload = await read_payload(request, CurlInput)
        return import_curl(payload)

    @app.post("/api/v1/requests/send-once", dependencies=[Depends(require_same_origin)])
    async def send_request_once(request: Request):
        return await request_lab.trial(await read_payload(request, TrialInput))

    @app.post(
        "/api/v1/requests/preview-batch", dependencies=[Depends(require_same_origin)]
    )
    async def preview_request_batch(request: Request):
        payload = await read_payload(
            request, BatchPreviewInput, max_input=MAX_BATCH_INPUT
        )
        return await request_lab.preview_batch(payload)

    @app.post(
        "/api/v1/workflows/preview",
        dependencies=[Depends(require_same_origin)],
    )
    async def preview_workflow_step(request: Request):
        payload = await read_payload(
            request, WorkflowPreviewInput, max_input=MAX_BATCH_INPUT
        )
        return await asyncio.to_thread(request_lab.preview_workflow, payload)

    @app.post(
        "/api/v1/local-jobs/from-workflow",
        status_code=201,
        dependencies=[Depends(require_same_origin)],
    )
    async def save_workflow_job(request: Request):
        payload = await read_payload(
            request, WorkflowJobInput, max_input=MAX_BATCH_INPUT
        )
        return await request_lab.save_workflow(payload)

    @app.post(
        "/api/v1/local-jobs/from-request",
        status_code=201,
        dependencies=[Depends(require_same_origin)],
    )
    async def save_request_job(request: Request):
        payload = await read_payload(request, JobInput, max_input=MAX_BATCH_INPUT)
        return await request_lab.save(payload)

    @app.get("/api/v1/runs")
    def runs(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: Annotated[str | None, Query(pattern=ID_PATTERN, max_length=128)] = None,
    ):
        try:
            return history.page(limit, cursor)
        except ValueError:
            return error(422, "INVALID_PARAMETERS", "分页参数无效。")
        except OSError:
            return error(503, "HISTORY_UNAVAILABLE", "运行目录暂时无法读取。")

    @app.get("/api/v1/runs/{run_id}/report")
    def report(run_id: Annotated[str, ApiPath(pattern=ID_PATTERN, max_length=128)]):
        try:
            return history.report(run_id)
        except FileNotFoundError:
            return error(404, "RUN_NOT_FOUND", "没有找到该运行记录。")
        except RunStoreError as exc:
            if exc.code == "RUN_NOT_FINALIZED":
                return error(409, exc.code, "运行日志尚未写入终态。")
            return error(503, "REPORT_UNAVAILABLE", "当前无法读取这份报告。")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            return error(503, "REPORT_UNAVAILABLE", "当前无法读取这份报告。")

    @app.websocket("/api/v1/runs/{run_id}/events")
    async def run_events(websocket: WebSocket, run_id: RunId):
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host")
        if origin != f"http://{host}":
            await websocket.close(code=1008)
            return
        try:
            await asyncio.to_thread(history.event_snapshot, run_id)
        except FileNotFoundError:
            await websocket.close(code=1008)
            return
        except EFFECT_READ_ERRORS:
            await websocket.close(code=1011)
            return

        await websocket.accept()
        last_snapshot = None
        sequence = 0

        async def emit(event_type: str, data: dict) -> None:
            nonlocal sequence
            sequence += 1
            await websocket.send_json(
                {
                    "type": event_type,
                    "run_id": run_id,
                    "sequence": sequence,
                    "at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    "data": data,
                }
            )

        try:
            while True:
                try:
                    snapshot = await asyncio.to_thread(history.event_snapshot, run_id)
                except FileNotFoundError:
                    await websocket.close(code=1008)
                    return
                except EFFECT_READ_ERRORS:
                    await emit("run.warning", {"code": "RUN_UNAVAILABLE"})
                    await websocket.close(code=1011)
                    return

                if snapshot != last_snapshot:
                    previous = last_snapshot
                    last_snapshot = snapshot
                    if previous is None or snapshot["status"] != previous["status"]:
                        await emit("run.state_changed", {"status": snapshot["status"]})
                    await emit("run.progress", snapshot["data"])
                    if snapshot["status"] in {
                        "completed",
                        "failed",
                        "cancelled",
                        "interrupted",
                    }:
                        await emit("run.finished", snapshot["data"])
                        await websocket.close(code=1000)
                        return
                await asyncio.sleep(0.25)
        except WebSocketDisconnect:
            return

    @app.get("/api/v1/runs/{run_id}/effect/cases")
    def effect_cases(
        run_id: RunId,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ):
        try:
            return case_page(history, run_id, offset, limit)
        except EFFECT_READ_ERRORS as exc:
            raise effect_error(exc) from None

    @app.get("/api/v1/runs/{run_id}/effect/cases/{case_id}")
    def effect_case(
        run_id: RunId,
        case_id: RunId,
        attempt: Annotated[int | None, Query(ge=1, le=100)] = None,
        step_offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ):
        try:
            return case_detail(history, run_id, case_id, attempt, step_offset)
        except EFFECT_READ_ERRORS as exc:
            raise effect_error(exc) from None

    @app.get("/api/v1/runs/{run_id}/effect/export")
    def download_effect(run_id: RunId, format: Literal["xlsx", "json", "zip"]):
        if not download_slot.acquire(blocking=False):
            raise LocalJobError(409, "EXPORT_BUSY", "正在导出另一份报告，请稍后重试。")
        temporary = None
        try:
            temporary = TemporaryDirectory(prefix="aiperf-effect-")
            path = Path(temporary.name).resolve() / f"{run_id}-effect.{format}"
            export_effect(history, run_id, format, path)
            return TemporaryDownload(
                path, DOWNLOAD_MEDIA[format], temporary, download_slot
            )
        except BaseException as exc:
            try:
                if temporary is not None:
                    temporary.cleanup()
            finally:
                download_slot.release()
            if isinstance(exc, EFFECT_READ_ERRORS):
                raise effect_error(exc) from None
            raise

    @app.get("/")
    def index():
        if not (dist / "index.html").is_file():
            return error(
                503,
                "UI_NOT_BUILT",
                "页面资源缺失，请先构建 Vue 或安装包含页面资源的 wheel。",
            )
        return FileResponse(dist / "index.html", media_type="text/html")

    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
    return app

"""Same-origin Vue assets, execution controls and history for the local manager."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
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
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from aiperf.errors import AIperfError
from aiperf.packages import PackageError
from aiperf.persistence.run_store import RunStoreError

from .effect_details import case_detail, case_page
from .effect_exports import export_effect
from .execution import CONFIG_ERRORS, LocalJobError, LocalRuns
from .history import History
from .request_batch import MAX_BATCH_INPUT
from .request_lab import (
    BatchPreviewInput,
    CurlInput,
    JobInput,
    RequestLab,
    TrialInput,
    import_curl,
    read_payload,
)

DIST = Path(__file__).resolve().parent / "dist"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"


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

    @app.get("/api/v1/local-jobs")
    def jobs():
        try:
            return {"items": local.catalog()}
        except OSError:
            return error(503, "JOBS_UNAVAILABLE", "暂时无法读取本机配置目录。")

    @app.get("/api/v1/local-jobs/preview")
    def preview(file: Annotated[str, Query(min_length=5, max_length=255)]):
        return prepare(file).facts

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
        "/api/v1/local-runs/{execution_id}/stop",
        status_code=202,
        dependencies=[Depends(require_same_origin)],
    )
    async def stop_run(
        execution_id: Annotated[str, ApiPath(pattern=r"^[0-9a-f]{32}$")],
    ):
        return local.stop(execution_id)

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
                    "at_utc": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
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

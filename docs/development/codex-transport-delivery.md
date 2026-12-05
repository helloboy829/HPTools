# Codex 传输与响应产物首批交付

基线：`dcb8a61`；本批只修改 Codex 负责的传输、持久化基础层、独立测试、依赖和进度文档。CC 负责的 `workflows/`、`test_workflow_*.py` 和交付说明保持其独立开发归属。

## 已实现及模块边界

- `src/aiperf/transport/models.py`：显式已授权 origin、连接/总超时、缓存/完整响应容量和连接数校验；响应事实与严格 JSON 解码。
- `src/aiperf/transport/render.py`：把已绑定的 RequestStep 转换为请求，保留重复 query/header/form/multipart 顺序；只展开显式 `{{secrets.NAME}}`，不执行 shell、不推断业务字段。
- `src/aiperf/transport/aiohttp_transport.py`：JSON、表单、文本、二进制和真实文件 multipart 单次 HTTP。附件只接受当前任务 allowlist 中的 AssetRecord/asset_id，原始 cURL 路径不能直接读取；可在正式测量前调用 `verify_assets()` 校验文件。
- `src/aiperf/persistence/capture.py`：可选的响应流式产物、跨块字面量秘密脱敏、源/存储字节上限、SHA-256、原子发布、失败/取消的不完整标记。路径由调用方提供，产物名由系统生成，磁盘操作在线程执行。
- `pyproject.toml`：固定 `aiohttp==3.13.5`；Windows/Python 3.11 的运行依赖版本记录在 [版本锁](../../requirements/windows-py311-runtime.txt)。
- 三个独立测试文件：`test_transport_models.py`、`test_http_transport.py`、`test_response_capture.py`；全局文档同步区分基础层进度与完整产品能力。

Transport 不导入 engine/workflows/FastAPI，也不根据 HTTP 200 评判效果。`HttpResponseFacts` 返回原始状态码与执行事实，HTTP 503 同样保留完整响应。底层不执行重试；效果重试由后续应用协调器创建新的 attempt。

## 公共 API 与调用方式

以下是供后续协调器调用的函数，参数由已确认配置提供；定义函数本身不会访问任何地址。

```python
from pathlib import Path

from aiperf.persistence import ResponseCapture
from aiperf.requests import RequestStep
from aiperf.transport import AiohttpTransport, TargetPolicy, TransportLimits


async def capture_one(
    step: RequestStep,
    policy: TargetPolicy,
    limits: TransportLimits,
    run_root: Path,
    capture_limit_bytes: int,
    credentials: dict[str, str],
):
    # run_root 必须为绝对路径；容量和目标授权由上层显式校验/提供。
    capture = ResponseCapture(
        run_root,
        max_bytes=capture_limit_bytes,
        secret_literals=tuple(value.encode("utf-8") for value in credentials.values()),
    )
    async with AiohttpTransport(
        target_policy=policy, limits=limits, secrets=credentials
    ) as transport:
        async with capture:
            facts = await transport.send(step, response_sink=capture.write)
    return facts, capture.artifact
```

性能调用 `await transport.send(step)` 即可，不启用正文产物；仍会完整读取响应并保留有界缓存，供协议/必要提取使用。同一 transport 应在整个 Run 内复用，结束时关闭，而不是每次请求重建连接池。文件请求另注入 `asset_store` 和 `assets={asset_id: AssetRecord}`。

`HttpResponseFacts.json_body()` 只解析完整缓存的 UTF-8 JSON：拒绝截断、不完整响应、重复 key 和非有限数字；JSON 字符串保持字符串，不二次解析。需要提取文件 ID 时，上层必须配置足够的响应缓存或后续实现受控提取器，不能把截断正文当作完整 JSON。

与 CC 的接入点为 `send_step(RequestStep) -> StepResponse`。后续适配器将本层事实转换为 StepResponse，并在提取所需时显式调用 `json_body()`；完整原始输出由产物流保存，不通过 StepResponse 复制所有正文。

## 计量、错误与资源策略

- `elapsed_ms` 覆盖发送、完整响应读取及所启用的 sink 写入；包含连接池等待，不含预先附件校验/请求渲染，也不是完整多步骤事务耗时。效果写盘耗时仅作诊断，性能正式测量不启用正文落盘。
- `response_headers_ms` 是收到响应头的时点；`first_body_byte_ms` 是首次观察到解码后正文块的时点，**不是 TTFT**。本批不解析 SSE 事件、不统计 token。
- 达到 `max_response_cache_bytes` 只截断内存缓存，继续读取到 EOF；超过 `max_response_bytes` 明确失败。字节数按解压后正文计数，不代表网络链路吞吐字节。
- `response_complete=True` 只表示 HTTP 正文消费结束，不表示 SSE 正常终止、业务成功或答案正确。
- 传输错误只输出稳定类别/原因及可用的 HTTP 状态、已读字节、未完成标记、已观测耗时，不输出 URL、正文、响应头或异常原文。取消继续向上传播。
- 不跟随重定向，不使用环境代理，不自动积累 Cookie，TLS 强制校验证书和主机名；可注入带内部 CA 的校验上下文。目标策略按精确 scheme/host/port 授权，尚未提供复杂 DNS 网段规则。
- aiohttp 3.13.5 对幂等请求有内部连接重试，本层通过受版本锁保护的 `_retry_connection=False` 关闭；控制点不存在时拒绝运行。真实 HTTP 测试确认复用连接断开时服务器只收到一次请求。升级依赖必须重新验证。
- 产物的 `complete` 表示 capture 作用域正常结束；调用方应让网络异常穿过该作用域。捕获异常并在作用域内吞掉会丢失网络失败信号。失败或取消后已落盘内容以 `complete=False` 发布；磁盘失败则抛出明确错误，不承诺一定能保留部分文件。
- 脱敏只保护调用方提供的已知字节形式；转义/编码后的凭据需额外提供。不自动识别任意业务隐私，不在此基础层提供完整导出脱敏策略。

## 验证

Windows / Python 3.11.11 / aiohttp 3.13.5：167 项测试通过（原基线 125 项，本批新增 42 项），启用 `ResourceWarning` 错误检查；Ruff 静态检查及本批 9 个 Python 文件格式检查通过。

已执行 `python -m pip wheel . --no-deps --no-build-isolation --wheel-dir dist`，生成 `dist/ai_perf-0.1.0-py3-none-any.whl`，并检查包含 transport/persistence 及 aiohttp 固定依赖元数据。该 wheel 不包含第三方依赖或前端；生成物留在被忽略的 dist 目录，不纳入源码提交。

```powershell
$env:PYTHONPATH = 'src'
& '.\.venv\Scripts\python.exe' -W error::ResourceWarning -m unittest discover -s tests/unit -q
& 'D:\software\conda\envs\llamafactory\python.exe' -m ruff check src/aiperf/transport src/aiperf/persistence tests/unit/test_http_transport.py tests/unit/test_response_capture.py tests/unit/test_transport_models.py
& 'D:\software\conda\envs\llamafactory\python.exe' -m ruff format --check src/aiperf/transport src/aiperf/persistence tests/unit/test_http_transport.py tests/unit/test_response_capture.py tests/unit/test_transport_models.py
```

测试覆盖线上真实字节格式、重复项/多文件、无自动重试、完整响应与小缓存独立落盘、解压后上限、超时/取消/附件句柄关闭、秘密安全诊断、跨块脱敏、部分产物和哈希。测试服务只绑定 `127.0.0.1` 随机端口，不调用真实内网接口。未监听的本地端口在不同 TCP 栈上可能被拒绝或超时，测试接受这两种真实连接失败，单次发送另由断连服务计数验证。

Linux 未执行验证；Windows 依赖版本锁不等于离线 wheelhouse，尚未在干净断网环境验证安装，也未提供 Linux 平台锁或 Worker 镜像。

## 后续边界

本批不是完整效果采集服务：尚缺业务输入快照、step/attempt 追加日志、Run 索引、检查点、有界重试/恢复、失败子 Run 和采集包导出。也未接入 CC 工作流、现有 Runner 或数据集，未实现 count/duration 循环性能、call_only 准备缓存、SSE/AI 指标、API/UI/Worker。下一步在 CC 完成后通过独立 application 适配器联调「上传 → 提取 ID → 业务调用 → 关联输入输出」。

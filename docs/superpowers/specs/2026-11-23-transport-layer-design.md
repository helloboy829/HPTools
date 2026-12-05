# HTTP 传输层设计（Transport v1）

- 日期：2026-11-23
- 状态：历史原型设计；当前基础层实现以 `docs/development/codex-transport-delivery.md` 为准，完整工作流以 12–14 规格为准。
- 依据：`docs/03_EXECUTION_ENGINE.md`、`docs/04_DATASET_AND_REQUESTS.md`、`docs/08_SECURITY_AND_RELIABILITY.md`、`docs/09_ROADMAP_AND_ACCEPTANCE.md`
- 范围：把已冻结的 `RequestStep` 发成真实 HTTP 请求，返回受限响应事实，并把传输失败映射为统一错误类别

> 2026-12-05 评审修订：本文件仍是未实现的原型设计，不能独立满足新工作流。正式方案必须支持效果输入输出流式落盘、完整响应消费、Dify/SSE 生成事件时点与性能统计。下文“到 max_response_bytes+1 就停止读取”只可用于明确标为截断/未完成的预览，不可作为完整请求成功耗时；不得用该时点计算正式 E2E。`RequestErrorCode` 当前在 engine 中，正式实现前需移到共享错误模块或重新审定依赖，避免与“不导入 engine”冲突。详见 `docs/03_EXECUTION_ENGINE.md` 与 `docs/12_EFFECT_AND_PERFORMANCE_WORKFLOW.md`。

## 1. 目标与非目标

### 目标

1. 新增独立的 `aiperf.transport` 包，Engine 不导入任何 HTTP 库。
2. 把单个 `RequestStep` 渲染为可发送的 `RenderedRequest`，支持 `none`、`json`、`form`、`text`、`binary` 和文本字段的 `multipart`。
3. 使用 aiohttp 发送请求，返回状态码、响应头、受限正文和耗时，不落盘。
4. 把传输失败映射为 `RequestErrorCode`，诊断不包含请求头值、正文、URL query 或文件路径。
5. 用本地 mock server 验证服务端实际收到的 method、路径、头、query 和 body。

### 非目标（本轮明确不做）

- multipart 文件上传与 Asset 绑定；
- 凭据注入、变量插值、多步骤变量传递；
- 业务成功判定、响应字段提取、评估规则；
- 重定向跟随、系统代理、自定义 TLS/CA；
- 自动重试、连接池调优、实时进度事件；
- Worker 打包、持久化和报告。

## 2. 包结构与依赖方向

```text
src/aiperf/transport/
  __init__.py
  models.py             # RenderedRequest / MultipartPayload / HttpResponseFacts / TransportError
  render.py             # render_step()
  aiohttp_transport.py  # AiohttpTransport
```

依赖方向：

```text
transport -> requests (RequestStep 等模型) -> errors / security
engine    -> 不依赖 transport
```

`transport` 不得导入 `engine`、FastAPI、SQLite 或平台命令。

## 3. 数据模型

### 3.1 `RenderedRequest`

| 字段 | 类型 | 约束 |
|---|---|---|
| `method` | `str` | 大写标准方法，来自 `RequestStep` |
| `url` | `str` | 绝对 `http`/`https` URL，已合并 query，不含 fragment |
| `headers` | `tuple[NameValue, ...]` | 保留顺序与重复键 |
| `body` | `bytes \| MultipartPayload \| None` | 与 `BodyKind` 对应 |
| `connect_timeout_seconds` | `float` | 有限正数，且不大于 total |
| `total_timeout_seconds` | `float` | 有限正数 |

所有字段在模型内校验；非法组合抛 `ValueError`。

### 3.2 `MultipartPayload` / `MultipartField`

- `MultipartPayload.parts: tuple[MultipartField, ...]`，至少一个。
- `MultipartField(name: str, value: str)`，只表示文本字段。
- 不包含文件字段类型；文件 part 在渲染阶段直接拒绝。

### 3.3 `HttpResponseFacts`

| 字段 | 类型 | 说明 |
|---|---|---|
| `status` | `int` | 100..599 |
| `headers` | `tuple[tuple[str, str], ...]` | 原始顺序与重复键保留 |
| `body` | `bytes \| None` | 最多 `max_response_bytes` 字节；不落盘 |
| `body_truncated` | `bool` | 响应体超过上限时为 `True` |
| `received_bytes` | `int` | 已读取的响应体字节数；未截断时等于正文长度，截断时等于上限 + 1 |
| `elapsed_ms` | `float` | 单调时钟测得的发送到响应体处理结束 |

### 3.4 `TransportError`

- 继承 `AIperfError`，错误码为 `RequestErrorCode`。
- `message` 固定为安全描述；`details` 只允许 `{"reason": <固定枚举/短原因>}`。
- 不把底层异常文本、URL、头值、正文或文件路径放入 `details`。

## 4. URL 渲染规则

`render_step(step, *, base_url: str | None = None, connect_timeout_seconds, total_timeout_seconds) -> RenderedRequest`

1. `step.url` 为绝对 URL 时，直接使用 `http`/`https`。
2. `step.url` 为相对路径时，必须提供绝对 `base_url`；否则 `REQUEST_BUILD_ERROR`。
3. `base_url` 必须是绝对 `http`/`https`，不得带 query、fragment 或 userinfo。
4. 拒绝以下输入（`REQUEST_BUILD_ERROR`）：
   - scheme 不是 `http`/`https`；
   - scheme-relative 形式（`//host/path`）；
   - URL 中含 CR/LF/TAB/空格；
   - userinfo（`user:pass@`）；
   - fragment（`#...`）；
   - 空 host 或非法端口；
   - `base_url` 自带的 query/fragment。
5. 合并 query 的顺序：`step.url` 的 query → `step.query`。重复键全部保留，空值保留。
6. 路径拼接使用 POSIX 语义，避免出现 `//`，但不做 `..` 归一化（由目标服务和授权策略负责）；不读取任何本地路径。

## 5. 请求头与正文渲染

### 5.1 请求头

- 顺序和重复键原样保留。
- 拒绝由传输层管理的头：`Content-Length`、`Transfer-Encoding`、`Connection`、`Proxy-*`。
- 用户显式 `Content-Type` 不被覆盖；缺失时按正文类型补充：
  - `json` → `application/json`
  - `form` → `application/x-www-form-urlencoded`
  - `multipart` → 不预先设置；由传输层用 `FormData` 生成，带 boundary
  - `text` → `text/plain; charset=utf-8`
  - `binary` → `application/octet-stream`
  - `none` → 不补充
- 敏感头值不在渲染错误中回显。

### 5.2 正文

| `BodyKind` | 渲染 |
|---|---|
| `none` | `body=None` |
| `json` | `json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))` 后 UTF-8 编码；不可序列化或含非有限数字时报错 |
| `form` | 值必须是 `tuple[tuple[str, str], ...]`；按顺序 URL 编码，重复键保留 |
| `text` | 值必须是 `str`，UTF-8 编码 |
| `binary` | `bytes` 原样；`str` 按 UTF-8 编码；其它类型报错 |
| `multipart` | 只接受文本 part；任一 `is_file=True` → `REQUEST_BUILD_ERROR` |

JSON 序列化失败、form 结构错误、text 类型错误都映射为 `REQUEST_BUILD_ERROR`，不静默降级。

## 6. 传输行为（`AiohttpTransport`）

### 6.1 构造与生命周期

```python
AiohttpTransport(
    *,
    max_response_bytes: int,  # 必填，正整数
    session: aiohttp.ClientSession | None = None,
)
```

- 超时完全来自 `RenderedRequest`，传输层不保存第二份默认值，避免配置漂移。
- 外部注入 `session` 时，`close()` 不关闭它；自建时 `close()` 关闭。
- 支持 `async with AiohttpTransport(...) as transport`。
- 会话创建参数：`trust_env=False`（不使用系统代理），不配置自动重定向。

### 6.2 `send(request) -> HttpResponseFacts`

- 使用 `aiohttp.ClientTimeout(total=request.total_timeout_seconds, sock_connect=request.connect_timeout_seconds)`。
- `allow_redirects=False`：3xx 原样作为状态码返回，不访问重定向目标。
- 不自动重试。
- 此处指传输层自身不隐藏重试；效果的显式有界重试由上层协调器管理，性能所有层均禁重试，见 `docs/14_MODE_POLICIES_AND_RECOVERY.md`。本原型仍未实现。
- 正文读取上限为 `max_response_bytes`：最多多读 1 字节判断截断；截断后停止读取并释放连接，`body` 保留上限内的字节。
- 响应头按原始顺序返回；不写入日志。
- 请求耗时从发送前记录到正文读取结束。

### 6.3 错误映射

| 底层情况 | `RequestErrorCode` |
|---|---|
| DNS 解析失败（`ClientConnectorDNSError`） | `DNS_ERROR` |
| 连接被拒绝/无法建立（`ClientConnectorError`） | `CONNECT_ERROR` |
| TLS/证书错误 | `TLS_ERROR` |
| 超时（`asyncio.TimeoutError` / `ServerTimeoutError`） | `REQUEST_TIMEOUT` |
| 连接被重置/响应体不完整 | `CONNECTION_RESET` |
| 非法 URL（`InvalidURL` 等） | `REQUEST_BUILD_ERROR` |
| 其它 aiohttp `ClientError` | `CONNECT_ERROR` |
| 未预期异常 | `ENGINE_INTERNAL_ERROR` |

- `asyncio.CancelledError` 不包装，原样向上抛出。
- 建连超时与整体超时目前统一映射为 `REQUEST_TIMEOUT`；`CONNECT_TIMEOUT` 只有在 aiohttp 提供可靠阶段信息后才区分，并在实现测试中验证。

## 7. 安全约束

- 不读取任何本地文件；文件 part 直接拒绝。
- 不跟随重定向，避免把授权请求带到未确认目标。
- 不使用系统代理。
- 诊断和异常不包含：完整 URL、query 值、头值、正文、文件路径、目标响应正文。
- 响应正文只在内存中受限保留，不落盘；调用方负责决定是否交给评估层。
- 目标地址由调用方显式提供；传输层不扫描、不发现目标。

## 8. 测试矩阵

使用标准库 `http.server.ThreadingHTTPServer` 绑定 `127.0.0.1:0`，在独立线程运行；测试结束后关闭。

| 测试 | 断言 |
|---|---|
| JSON 请求 | 服务端收到 method/path/Content-Type/精确 body |
| form 请求 | 重复键与顺序被保留 |
| text/binary/none | 正文与长度符合预期 |
| multipart 文本 | boundary 存在、文本字段被解析 |
| 文件 multipart | 抛 `TransportError(REQUEST_BUILD_ERROR)`，且服务端未收到请求 |
| query 与重复头 | 顺序保留，空值保留 |
| 响应事实 | 状态码、响应头顺序、body、elapsed、received_bytes |
| 大响应 | `body_truncated=True`，`len(body)==max_response_bytes` |
| 超时 | `REQUEST_TIMEOUT` |
| 连接拒绝 | `CONNECT_ERROR` |
| 相对 URL | 有 `base_url` 成功；无 `base_url` 报错 |
| URL 安全 | userinfo、fragment、CRLF、scheme-relative、非 http(s) 被拒绝 |
| 受管头 | `Content-Length` 等被拒绝 |
| 诊断安全 | 错误信息与 details 不含 URL、头值、正文或路径 |
| 生命周期 | 外部 session 不被关闭；自建 session 被关闭 |

## 9. 依赖与交付

- `pyproject.toml` 增加 `aiohttp==3.13.5`（当前本机版本）。
- 本项目 wheel 仍为 `py3-none-any`，但运行需要 aiohttp 及平台 wheel。
- 离线交付需分别准备 Windows 与 Linux 的 aiohttp 依赖锁和 wheel；本轮只在本机 Windows 验证。
- Python 3.11+。

## 10. 未决事项

1. 响应正文默认是否保留受限样本，需在 M5 评估设计时确认；本轮传输层保留受限正文供调用方使用。
2. `CONNECT_TIMEOUT` 与 `REQUEST_TIMEOUT` 的可靠区分需在实现后按实际 aiohttp 行为验证。
3. `max_response_bytes`、超时和连接数的业务默认值待部署环境确认；本轮由调用方显式传入。
4. multipart 文件上传与 Asset 绑定、凭据注入、变量插值分别单独立项。

# 06 管理端 API 与 UI

## 1. 范围

本文件规定 Windows 管理端的 API/UI 职责和建议接口。该接口基线是为补齐现有规格提出的建议，正式实施前需要和前端、运维及单用户/多用户边界一起评审。Linux 不提供管理 Web API。

2026-12-05 增补：页面必须服务离线的 cURL 批量效果采集、输入输出下载与相同数据集按量/时长性能测试，参见 [12 工作流](12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)。采用离线 Vue 静态资源，浏览器不依赖公网/CDN，内网不运行 npm。当前页面提供「本机测试」和「请求调试」两个入口。可选择已准备的配置，或基于请求草稿生成单用例或批量任务配置。已实现接口见下文。

## 2. API 约定

### 2.1 通用约定

- 路径前缀建议 `/api/v1`；JSON 使用 UTF-8，时间使用 RFC 3339 UTC，例如 `2026-11-19T02:00:00Z`。
- ID 使用 UUID 字符串；分页使用 `limit`、`cursor`，默认排序稳定。
- 成功响应包含稳定资源 ID 和必要元数据；创建任务与启动 Run 是不同操作。
- 输入使用 Pydantic/等价 Schema 验证；未知字段策略须统一，不能让前端绕过服务端限制。
- 上传采用 `multipart/form-data` 流式处理；服务端先写临时文件并完成校验，成功后原子提交。
- 破坏性操作需确认，并按任务状态限制删除；历史 Run 不能因删除模板而变得不可解释。
- HTTP 错误状态表达请求/API 层问题；业务规则失败属于已完成测试结果，不是 API 错误响应。

### 2.2 错误响应

建议统一结构：

```json
{
  "error": {
    "code": "CONCURRENCY_LIMIT_EXCEEDED",
    "message": "并发必须在允许范围内",
    "details": [{"field": "execution.concurrency", "reason": "maximum is 100"}],
    "request_id": "uuid"
  }
}
```

`message` 和 `details` 不能包含凭据。错误码应稳定并有目录；不要把 Python traceback 原样返回给浏览器。

## 3. 已实现的本机接口与建议 API 资源

Windows 本机版实现以下接口。工作区与 CLI 共用，单个 Web 服务进程一次受理一个执行，状态轮询显示当前或最近一次页面执行。通用历史及汇总接口仅返回白名单字段。效果采集明细接口按需读取去凭据后的采集正文。

| 方法与路径 | 用途 | 主要验证 |
|---|---|---|
| `GET /api/v1/health` | 本机服务健康状态 | 仅返回状态 |
| `POST /api/v1/requests/parse-curl` | 将单条 POSIX / 浏览器 bash cURL 解析为请求草稿 | 同源 JSON。输入 `command`，返回 `draft`、`body_source`、凭据引用及附件/重定向提示。解析过程不联网 |
| `POST /api/v1/requests/send-once` | 发送一次草稿请求并返回状态、耗时和有界文本预览 | 同源 JSON。校验 `draft`、`origin`、`authorized: true`，可提交 `timeout_seconds` 和临时 `credentials`。与本机测试互斥 |
| `POST /api/v1/requests/preview-batch` | 校验批量数据并预览绑定后的请求正文 | 同源 JSON。输入 `draft`、`batch`，返回 `case_count`、来源字段 `fields` 和最多 3 条 `samples`。无映射时仅返回用例数和字段提示。预览不发送目标请求 |
| `POST /api/v1/local-jobs/from-request` | 保存请求为本机效果或性能任务 | 同源 JSON。校验草稿和授权，可携带 `batch`。仅效果任务可加 `response_check`。性能设置 `concurrency`，以及 `request_count` 和 `duration_seconds` 二选一。返回 `201`、配置名、Run ID、用例数和凭据环境变量名 |
| `GET /api/v1/local-jobs` | 列出 `jobs/` 下的 JSON 文件名 | 仅列出顶层常规文件 |
| `GET /api/v1/local-jobs/preview?file=…` | 查看 Run ID、测试模式、授权目标、执行参数、配置 SHA-256 和可用操作 | 验证配置、目标授权及并发上限，不发送目标请求 |
| `POST /api/v1/local-runs` | 启动测试或请求续跑效果采集 | 同源、`authorized: true`、预览的文件名、SHA-256 与 `action`，共享执行层校验 Run 锁及快照 |
| `POST /api/v1/local-runs/{execution_id}/stop` | 请求停止当前执行 | 同源、当前执行 ID。返回 `202` 后通过轮询等待清理完成 |
| `GET /api/v1/local-execution` | 读取执行状态和错误码 | 进程重启后清空状态，历史 Run 仍在 SQLite |
| `GET /api/v1/runs` | 按 Run ID 排序读取列表 | `limit`、`cursor` 分页 |
| `GET /api/v1/runs/{run_id}/report` | 读取白名单汇总字段 | 未写入终态时返回 `409 RUN_NOT_FINALIZED` |
| `GET /api/v1/runs/{run_id}/effect/cases` | 读取效果用例索引 | `offset`、`limit` 分页，每页最多 50 条 |
| `GET /api/v1/runs/{run_id}/effect/cases/{case_id}` | 读取尝试列表及一步的输入输出预览 | `attempt`、`step_offset`，产物校验后每份最多预览 8 KiB |
| `GET /api/v1/runs/{run_id}/effect/export?format=…` | 下载整个 Run 的效果明细 | `xlsx`、`json`、`zip`，超过上限返回 `413` |

三个效果接口只适用于已写入终态的本机效果 Run，包含失败和中断的 Run。明细接口区分未记录、采集不完整、校验失败和显示截断。

请求调试草稿上限为 256 KiB。批量预览与保存的 JSON 请求体上限为 13 MiB，预留数据文件转义空间。试发最多读取 4 MiB 响应，UTF-8 预览上限为 64 KiB，关闭重试和重定向。

`batch` 包含 `format`（`csv`、`json` 或 `jsonl`）、UTF-8 文本 `text` 和 `mappings`。数据上限为 2 MiB、5,000 条。最多指定 32 条 `{ "source": "/字段", "target": "/inputs/字段" }` 映射，来源以用例数据对象为根，目标以草稿 JSON 正文为根。服务端校验全部用例，批量保存至少需要一条映射。每条预览正文限 16 KiB，超限时 `body_source` 为 `null`。

保存生成一个 `aiperf-local/1` 配置和用例 JSONL，写入前重新校验，且不发送目标请求。配置只存凭据引用和环境变量名。`response_check` 可指定 `{ "pointer": "/data/status", "equals": "succeeded" }`。成功 HTTP 响应中的 JSON 字段缺失或与期望字符串不一致时，记录 `VALIDATION_FAILURE` 并保留采集响应。非成功 HTTP 状态及无效 JSON 分别归类。性能任务按协议统计，不应用效果业务规则。页面批量映射当前仅覆盖单步骤 JSON 正文，附件绑定和多步骤仍使用任务配置。

下表保留长期接口建议。当前实现以本节上表为准。更多运行细节见[Windows 本机交付说明](development/web-history-delivery.md)。

| 方法与路径 | 用途 | 主要验证 |
|---|---|---|
| `GET /api/v1/health` | 本机服务健康状态 | 不返回秘密、完整路径或环境变量 |
| `GET/POST /api/v1/environments` | 查询/创建 API 环境 | URL、名称和安全策略 |
| `GET/PATCH/DELETE /api/v1/environments/{id}` | 管理环境 | 被任务引用时的删除策略 |
| `POST /api/v1/environments/{id}/connectivity-check` | 低负载连通性检查 | 单独确认，不等同压力测试 |
| `GET/POST /api/v1/request-specs` | 管理请求/工作流定义 | step ID、变量引用、规则 Schema |
| `GET/PATCH/DELETE /api/v1/request-specs/{id}` | 修改请求定义 | 被历史 Run 快照引用时保留版本 |
| `POST /api/v1/datasets` | 创建数据集元信息 | 格式、大小和文件数量限制 |
| `POST /api/v1/datasets/{id}/versions` | 上传/导入新版本 | 分块/流式保存；安全校验 |
| `GET /api/v1/datasets/{id}/versions/{version}/preview` | 分页预览和字段映射 | 不返回未授权的大量文件内容 |
| `POST /api/v1/tasks/validate` | 运行前/导出前配置校验 | 目标、授权、引用、并发和附件 |
| `GET/POST /api/v1/tasks` | 查询/创建任务配置 | 服务端输入 Schema |
| `GET/PATCH/DELETE /api/v1/tasks/{id}` | 管理任务配置 | Run 快照不可变 |
| `POST /api/v1/tasks/{id}/runs` | 启动 Windows 本机 Run | 目标确认、并发上限、单机资源 |
| `GET /api/v1/runs` | 分页列出执行实例 | 过滤状态、目标和时间范围 |
| `GET /api/v1/runs/{id}` | 读取 Run 快照与 summary | 不暴露凭据或未脱敏响应 |
| `POST /api/v1/runs/{id}/cancel` | 取消运行 | 幂等；只停止派发并按策略清理 |
| `GET /api/v1/runs/{id}/requests` | 分页读取逐请求结果 | 不一次性载入大型结果 |
| `GET /api/v1/runs/{id}/errors` | 查询分类错误和失败样本 | 敏感内容脱敏 |
| `GET /api/v1/runs/{id}/report` | 获取报告模型或下载 | 版本和字段稳定 |
| `POST /api/v1/packages/tasks` | 生成任务 ZIP | 导出前校验；可返回流式下载 |
| `POST /api/v1/packages/results/import` | 上传并导入结果 ZIP | 暂存、校验、幂等和大小限制 |
| `GET /api/v1/packages/imports/{id}` | 查看导入记录 | 状态、校验摘要和冲突信息 |
| `POST /api/v1/dataset-imports` | 上传数据/附件 ZIP 或导入显式本机目录 | 根目录、路径、大小、文件数、来源；先预览再提交 |
| `GET/PUT /api/v1/request-specs/{id}/bindings` | 查看/保存用例到请求字段的显式绑定 | 源/目标 Pointer、类型、冲突、凭据隔离 |
| `POST /api/v1/request-specs/{id}/render-preview` | 预览选定用例的业务请求 | 不联网，不展开真实秘密，不读取任意路径 |
| `GET /api/v1/runs/{id}/captures` | 分页查看效果输入输出关联记录 | 内容权限、产物完整性和缺失原因 |
| `POST /api/v1/runs/{id}/capture-exports` | 生成并下载业务输入输出采集包 | 只含当前 Run，manifest/哈希、去凭据、完整性；不上传外网 |

路由是推荐命名，不应在缺少产品确认时当作兼容 API 承诺。正式发布后需对接口进行版本治理。

## 4. WebSocket 进度通道

建议路径：`/api/v1/runs/{run_id}/events`。客户端先获取当前 Run 快照，再建立 WebSocket；事件包含递增 `sequence`，允许断连后通过轮询快照恢复，不依赖事件历史永久保留。

建议事件：

```json
{"type":"run.progress","run_id":"uuid","sequence":12,
 "at_utc":"2026-11-19T02:01:00Z",
 "data":{"scheduled":80,"completed":72,"success":68,"failed":4,"in_flight":8}}
```

其他事件：`run.state_changed`、`run.summary_updated`、`run.warning`、`run.finished`。不要通过事件传递 Authorization、Token、完整二进制响应或秘密变量值。高频逐请求事件可采样或批量合并，完整结果从分页 API 获取。

WebSocket 只服务 Windows 本机 Run 展示；第一阶段不声称可实时监控 Linux 离线任务。

## 5. 页面结构建议

1. **总览**：最近 Run、运行状态、失败概览、存储/版本健康信息。
2. **API 环境**：目标地址、认证类型、秘密引用、连通性检查和授权提示。
3. **请求定义**：单请求编辑、多步步骤列表、cURL 导入草稿；选择数据源字段与请求目标位置并预览，重定向意图单独展示。
4. **数据集**：模板下载，JSONL/JSON/CSV 与数据/附件 ZIP 导入、本机目录入口、显式字段映射、预览、附件状态和版本历史。
5. **任务配置**：区分效果/性能、执行端与数据快照。效果默认一次遍历；性能二选一“请求量/持续时间”，分别显示请求数或秒/分钟、并发、超时和收尾提示。服务端拒绝冲突输入。
6. **运行监控**：Run 状态、请求数、错误类别、时延摘要；可取消 Windows Run。
7. **结果详情**：效果展示逐条输入、输出/失败、采集完整性与未评估状态，支持采集包下载；性能展示指标、样本覆盖/循环次数及计数来源，TTFT 不可测显示原因。可从效果 Run 的相同 DatasetVersion 创建性能 Run。
8. **导入/导出**：任务包导出、结果包导入校验、导入历史和冲突处理。
9. **设置**：应用目录、日志和结果保留、版本信息；秘密配置入口需严格限制显示/导出。

页面操作应说明 destructive/负载行为。例如“开始压测”必须展示目标 URL、并发、请求数、数据集版本和授权确认，不应把确认藏在默认勾选项里。

时长任务展示派发时长和收尾宽限，不将“派发 10 分钟”说成程序精确在 10 分钟退出。效果 Run 无 expected 时允许采集；不能把请求完成绿色提示解释为答案正确。普通报告与业务输入输出下载分别提供。

多接口场景必须提供工作流草稿界面：导入多条 cURL、方言与选项诊断、步骤排序、从响应样例/显式试跑结果选择输出、连线绑定下一步字段、保存复用。智能推荐显示依据和歧义，不自动发起试跑；渲染预览不联网。性能配置明确选择每次上传的端到端范围或预上传后仅业务调用，结果展示逻辑事务与实际 HTTP 数量。详见 [13 工作流规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)。具体路由待模型设计时补齐，不将现有 parse-curl 单命令接口冒称为工作流编排接口。

效果页面以结果/采集覆盖率为主，提供重试开关、总尝试次数（含首发）、间隔/退避/类别、等待重试状态、“继续未完成”“重跑失败项/所选用例”和尝试历史。启动后可列出可恢复任务，验证快照后继续，成功项不重复；耗时仅为诊断，不作效果评分。性能页面禁用重试/自动续跑和答案评估，服务端也拒绝绕过；失败如实统计。多步性能默认选择完整链路，可手动切换仅业务调用，并展示准备阶段与正式窗口，详见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)。恢复/失败重跑路由在完整模型实现时补齐，当前尚未提供。

## 6. UI 校验与可访问性

- 前端做即时字段提示，后端对所有输入再验证。
- 校验错误显示字段路径、简明原因和修复方向，不只显示“请求失败”。
- 页面状态要区分 API 请求失败与 Run 执行失败。
- 大型结果和数据集采用分页/虚拟列表，不一次渲染全部记录。
- 上传显示文件名、大小、哈希/校验状态和失败原因；不显示秘密内容。
- 进度指标注明统计口径和样本数；未完成时不展示为最终结果。
- 颜色不是唯一状态提示；表单和表格使用键盘可访问控件。

## 7. 本机安全边界

当前产品默认访问 `127.0.0.1:8000`。若服务未来绑定到局域网地址，必须在开放之前确定身份认证、CSRF、CORS、会话、TLS、审计和多用户权限。不得仅因它是“内网工具”就无认证监听所有网卡。

如使用浏览器 Cookie 会话，状态改变请求应实施 CSRF 防护；如使用 bearer 凭据，存储和日志脱敏规则需明确。健康检查不应泄漏操作系统环境变量或完整文件系统路径。

## 8. 待确认

1. API 是否作为本地使用的长期兼容接口，或仅供内置前端使用。
2. 是否需要登录、用户角色和本机多用户隔离。
3. 是否需要从 UI 管理 Linux Worker 本地秘密（按隔离架构建议不要远程管理）。
4. 结果报告导出 PDF/HTML/CSV/XLSX 的首期范围。
5. WebSocket 进度频率、重连期限和取消确认交互。

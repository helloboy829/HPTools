# 05 任务包与结果包协议

## 1. 目标和兼容原则

任务包与结果包是 Windows 和 Linux Worker 之间的离线交换格式，不是数据库备份或执行中通信协议。协议必须可校验、可版本化、可审计，并且在任何目标请求发送前完成完整的安全校验。

协议名称建议为 `aiperf-task` 和 `aiperf-result`。首个正式版本草案为 `1.0`；在评审冻结前字段仍属建议。未知且影响执行含义的字段不得静默忽略。接收端不支持的主版本应拒绝；次版本兼容策略应由 Schema 和 capability 明确。

**2026-12-05 版本修订：** `schemas/1.0/` 保留原固定请求数协议草案，下面原有 1.0 JSON 示例仅解释历史布局。新增 `schemas/1.1/` 草案表达 effect/performance、dataset_once/count/duration、显式请求绑定与输入输出产物；当前没有可执行任务/结果包服务支持这些草案。新任务不能伪装为 1.0，也不能因只升次版本就推定旧 Worker 能执行，必须明确版本/能力检查并拒绝未知语义。

**2026-12-06 采集交付：** 独立的 `aiperf-capture` 1.3 已有导出与只读校验器，格式见 [schemas/1.3](../schemas/1.3/README.md)，运行与限制见[交付说明](development/capture-report-delivery.md)。它携带单个效果 Run 的快照、用例、全部 attempt/step、输入输出和可选引用附件，不执行快照、不导入数据库；不能当作本文的 task/result 协议或 Worker 能力。

### 1.1 新需求的协议字段（1.1 草案）

- `task.test_kind`：`effect` / `performance`；每次 Run 固定同一 DatasetVersion 和配置版本。
- `execution.mode` 仍为 `fixed_concurrency`；`stop_condition` 为独立对象，effect 使用 `{"kind":"dataset_once"}`；performance 二选一 `{"kind":"request_count","request_count":300}` 或 `{"kind":"duration","duration_seconds":600}`。不同时携带两个停止值。
- effect 的 dataset_mode 为 sequential 且启用 capture；performance 为 cycle，正文采集显式配置。duration 必须给出在途收尾宽限；非零 warmup 在当前版本拒绝。
- `bindings` 描述用例 Pointer 到请求步骤目标的映射及 identity/json_string 转换；同一源可绑定多个位置，不自动解释含点 key 或二次 JSON。
- `capture_policy` 记录正文采集、去凭据和单产物/总量上限；启用采集必须给出容量，具体值不在 Schema 中虚构默认。
- 逐请求记录固定 `case_id`、`request_index`、`cycle_index`、attempt、效果评估状态、采集完整性及输入/输出产物引用；失败也有记录。产物必须校验大小/哈希/路径。
- summary 记录停止原因、派发/收尾时长、唯一用例数和指标不可测原因；duration 的计划请求数可为空，不猜测为 0。token 计数来源与 TTFT 的可用性可追踪。

建议 required_capabilities 使用 `effect-capture`、`duration-stop`、`dataset-cycle`、`request-bindings`、`sse-metrics` 等明确能力；实际使用什么就声明什么。不可只校验 JSON 结构后跳过能力、引用、目标或凭据检查。

## 2. ZIP 目录结构

### 2.1 任务包

```text
<package-id>.aiperf-task.zip
├── manifest.json
├── task.json
├── datasets/<dataset-version-id>.jsonl
├── assets/<asset-id>                 # 原始字节，不按用户文件名落盘
└── checksums.sha256
```

`manifest.files` 是文件清单权威来源，列出除 `manifest.json` 和 `checksums.sha256` 外的所有载荷文件、大小和 SHA-256。`checksums.sha256` 逐行列出 `manifest.json` 与所有载荷文件的散列，用于在没有解析 ZIP 的情况下检查转运完整性；它不列出自身，因此不存在自引用。接收端要比较两份清单中的载荷散列是否一致。压缩 ZIP 使用标准 ZIP 格式；不支持加密 ZIP。压缩级别不影响语义。

### 2.2 结果包

```text
<run-id>.aiperf-result.zip
├── manifest.json
├── summary.json
├── requests.jsonl
├── steps.jsonl
├── validation.jsonl
├── errors.jsonl
├── worker.log                      # 可选、脱敏、受大小限制
└── checksums.sha256
```

如实现选择单一 `results.jsonl`，必须在协议版本内统一，不可让不同 Worker 同版本产生互不兼容布局。

## 3. manifest 草案

任务包和结果包共用顶层结构，`kind` 区分类型：

```json
{
  "format": "aiperf-package",
  "kind": "task",
  "schema_version": "1.0",
  "package_id": "uuid",
  "created_at_utc": "2026-11-19T02:00:00Z",
  "producer": {
    "app_version": "1.0.0",
    "engine_version": "1.0.0"
  },
  "compatibility": {
    "minimum_worker_version": "1.0.0",
    "required_capabilities": ["multipart", "jsonl-dataset"]
  },
  "task_id": "uuid",
  "task_snapshot_sha256": "64-lowercase-hex",
  "files": [
    {
      "path": "task.json",
      "size_bytes": 2048,
      "sha256": "64-lowercase-hex",
      "media_type": "application/json"
    }
  ]
}
```

结果包额外要求：`kind: "result"`、`run_id`、`source_task_package_id`、`source_task_snapshot_sha256`、`worker_version`、`producer.engine_version`、`started_at_utc`、`finished_at_utc` 和终态。字段值必须由 Schema 校验。

`task_snapshot_sha256` 对 `task.json` UTF-8 原始字节计算 SHA-256；这样不会因 JSON key 顺序、空白或 Unicode 规范化差异产生不同摘要。manifest 本身不参与任务快照摘要。

## 4. task.json 草案

```json
{
  "schema_version": "1.0",
  "task": {
    "task_id": "uuid",
    "name": "example",
    "target": {
      "base_url": "https://authorized.example/api",
      "authorization_acknowledged": true,
      "authorization_reference": "change-ticket-or-owner-reference"
    },
    "execution": {
      "mode": "fixed_concurrency",
      "request_count": 100,
      "concurrency": 10,
      "connect_timeout_seconds": 5,
      "request_timeout_seconds": 30,
      "warmup_count": 0,
      "retry_policy": "none"
    },
    "request_spec": {},
    "dataset": {
      "version_id": "uuid",
      "path": "datasets/dataset-version-id.jsonl",
      "format": "jsonl",
      "sha256": "64-lowercase-hex"
    },
    "credential_refs": [
      {"name": "API_TOKEN", "required": true, "source": "worker_local"}
    ]
  }
}
```

`authorization_acknowledged` 是用户确认记录，不构成网络授权的技术证明。导出端和 Worker 均需对目标地址执行安全策略。真正的秘密不得放在 `credential_refs` 中。

## 5. 结果记录草案

`requests.jsonl` 每行一条逻辑事务结果，建议包含：

```json
{
  "run_id": "uuid",
  "transaction_id": "uuid",
  "request_index": 1,
  "dataset_row_id": "row-0001",
  "status": "completed",
  "started_at_utc": "2026-11-19T02:01:00Z",
  "duration_ms": 512.4,
  "http_status": 200,
  "success": true,
  "error_code": null,
  "validation_summary": {"passed": 2, "failed": 0, "not_evaluable": 0}
}
```

`steps.jsonl` 存工作流步骤级请求结果；`validation.jsonl` 存规则 ID、结果和安全说明；`errors.jsonl` 存脱敏分类错误。`summary.json` 存最终 Run 状态、配置摘要、指标、计数、版本和统计口径标识。请求结果禁止默认保存秘密响应正文。

### 5.1 效果正文与外网评估采集包

1.1 的 effect Worker 结果包必须能携带任务/数据快照、逐条业务输入输出产物、所需附件和引用；全部纳入 manifest/哈希清单。performance 默认不携带正文。日志、通用统计 JSON 和 CSV 只存轻量事实，不夹带认证信息或完整正文。

Windows 从本机或导入 Run 再导出用于外网评估的采集包，建议布局：

```text
<run-id>.aiperf-capture.zip
  manifest.json              # format=aiperf-capture，schema_version=1.1
  snapshot.json              # 固定请求/绑定/数据与执行参数；无秘密
  dataset.jsonl              # 当前 Run 的用例、expected 和来源
  records.jsonl              # 一次逻辑采集一行，含失败/产物关联
  inputs/<artifact-id>       # 实际业务输入，凭据已去除
  outputs/<artifact-id>      # 原始业务正文/流式事件及最终输出
  assets/<asset-id>          # 仅按引用包含评估必需附件
  checksums.sha256
```

`capture-manifest.schema.json` 与 Worker manifest 分开；采集包不执行、不自动上传公网。manifest.files 列出所有载荷（不列 manifest/checksums 自身），checksums 列 manifest 与载荷，沿用第 2 节的无自引用规则。接收脚本按 run/case/request ID 关联记录，不靠文件名顺序。

业务输入输出必须保留类型和来源并去除凭据；不是“删除所有业务正文”。如容量不足、截断或丢失，文件/记录/manifest 的完整性标志必须一致；完整采集包不能包含未声明缺失的记录。没有 HTTP 响应的失败记录保留 input、错误事实和空 output，不假造输出。具体数据带出范围、附件和保留期由使用环境配置。

## 6. 校验与解包要求

接收端应先检查中央目录和元数据，再安全解压到新建临时目录。校验通过并完成原子移动/提交后才允许执行或导入。

必须拒绝：

- `..`、绝对路径、盘符、UNC、混合分隔符逃逸、规范化后逃逸根目录的条目；
- 符号链接、重复规范化路径、大小写折叠冲突（尤其 Windows 导入）、目录/文件冲突；
- 声明文件缺失、大小或 SHA-256 不匹配、未声明的额外执行文件；
- 不支持的 schema 主版本、未知必需能力或任务 Engine 不兼容；
- 包内真实凭据（按已知字段和值策略检测；不能把扫描结果视作绝对保证）；
- 超过配置的压缩文件数、解压总大小、单文件大小或压缩比限制。

具体资源阈值须配置并记录版本，数值待部署环境和数据规模确认。解压过程不能直接使用 ZIP 内路径拼接目标路径；每个文件解析后必须确认在隔离根目录内。

## 7. 目标与秘密校验

- 目标 URL 必须是用户显式配置并确认的地址。
- Worker 在启动前检查 scheme、host、port、解析后的地址及重定向策略。
- Linux 本地 secret provider 必须能解析所有 required credential ID；缺失时不得发请求。
- Worker 不因导入任务包自动设置系统代理或执行包内命令。
- 任务包不得包含环境变量全量转储、Shell 脚本或可执行插件。

允许访问私有内网地址是产品场景需要；因此不能简单封禁全部 RFC1918 地址。授权白名单、网段/端口范围和 DNS 解析变化策略待部署方确认。

## 8. 结果导入和幂等

Windows 导入流程：验证 ZIP → 验证 manifest/哈希/关联 → 暂存和解析 → 数据库事务写入导入记录和 Run → 原子移动附件/日志 → 返回结果。

建议按 `result package_id` 幂等：同一 package ID 和相同内容再次导入返回已导入记录；相同 ID 但内容哈希不同则拒绝并提示冲突。不得用同名文件覆盖既有执行记录。

若结果包引用未知任务，建议仍允许以只读孤立 Run 导入并标示“缺少原始任务元数据”，但必须匹配自身内嵌的任务快照摘要。该行为待确认。

## 9. JSON Schema

当前仓库附带首版机器可校验 Schema：

- [`schemas/1.0/manifest.schema.json`](../schemas/1.0/manifest.schema.json)
- [`schemas/1.0/task.schema.json`](../schemas/1.0/task.schema.json)
- [`schemas/1.0/result-summary.schema.json`](../schemas/1.0/result-summary.schema.json)
- [`schemas/1.0/request-record.schema.json`](../schemas/1.0/request-record.schema.json)

这些 Schema 以 JSON Schema Draft 2020-12 编写，是**协议草案**；提交实现前应以实际请求模型和结果模型做一致性评审，再将 Schema 同时用于导出校验、导入校验和协议测试。复杂的 ZIP 路径安全、内容哈希、跨字段一致性及执行安全校验无法仅由 JSON Schema 表达，接收端必须另外实现并测试。

1.1 草案入口：[task](../schemas/1.1/task.schema.json)、[manifest](../schemas/1.1/manifest.schema.json)、[summary](../schemas/1.1/result-summary.schema.json)、[request record](../schemas/1.1/request-record.schema.json)、[capture manifest](../schemas/1.1/capture-manifest.schema.json)。版本升级与能力拒绝必须在两端同时实现，不能把草案文件存在当作包功能已可用。

进一步的[上传后调用规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)需要步骤输出来源绑定、受约束的响应提取、上传作用域/测量范围和 skipped 结果。目前 1.1 的 bindings 仅表达数据集 Pointer，extract 尚不充分，不能宣称能跨端交换可执行工作流；正式实现前必须版本化扩展模型/Schema，并增加能力拒绝与往返测试。现有 Schema 保持原有语义，执行协议扩展另行版本化。

### 9.1 效果重试/恢复的后续协议

用户已确定效果支持重试/断点/失败续跑、性能单次执行，以及默认完整链路/用户可调范围，详见 [14 规格](14_MODE_POLICIES_AND_RECOVERY.md)。旧 1.1 的 retry_policy=none、attempt_index=1 只适用原草案，不能用于声称新效果恢复已兼容。

新增 [1.2 模式策略 Schema](../schemas/1.2/run-policy.schema.json) 描述 effect/performance 的 retry/recovery/capture/evaluation 组合；它随后被 [1.2 task Schema](../schemas/1.2/task.schema.json) 复用。性能拒绝任何非单次尝试、自动续压或内容评估。模式策略 Schema 本身不是完整 1.2 包协议。

### 9.2 1.2 可执行任务包预检（部分实现）

1.2 已新增任务 manifest/task JSON Schema 和布局说明，复用 1.2 `run-policy`。`aiperf validate-task` 以只读方式验证 task ZIP 的成员路径/类型、压缩与容量限制、manifest 文件表、SHA-256 清单、任务快照摘要、JSONL Dataset、显式目标授权、工作流模型、业务凭据引用、附件/Tokenizer 资源引用和 effect/performance 策略组合。验证不解压文件、不发网络请求，结果仅返回安全元数据。Windows CLI `export-task` 将读取本地任务配置，在不解析凭据值、不创建可执行 Transport 的路径中验证数据集与资源，生成 1.2 包并在原子发布前回验。子 Run 保留父快照摘要、选择模式、精确选择用例及来源 attempt 索引。

当前阶段已交付 Windows 本机 CLI 与“本机测试”页面导出/下载。Linux Worker、Worker 能力协商、跨端执行验收、执行恢复、结果 ZIP、结果导入及幂等安排在二期或后续范围；不得把本期导出/预检通过宣称为 Linux Worker 可运行。1.0/1.1 原义保持不变；不得将效果采集 ZIP 1.3 当作可执行包。

命令示例（limits 文件需提供全部正整数/压缩比上限字段）：

```powershell
python -m aiperf validate-task --package "D:\transfer\task.aiperf-task.zip" --limits "D:\AI-PERF\task-package-limits.json"
```

后续记录至少包含 logical case、attempt_id/index、step、parent/root_run_id、检查点版本/快照哈希、重试预算/原因/等待、恢复来源与有效输出选择；保存所有失败尝试，不只导出最终成功。结果导入/合并按稳定身份幂等，不依靠 case_id 覆盖历史。凭据值不能进入检查点。

## 10. 待确认

1. Schema 文件的 JSON Schema 方言和版本升级规则。
2. ZIP 文件数、大小、压缩比和单附件上限。
3. Checksums 是否单独文件或只存在 manifest。
4. Worker 与 Engine 的兼容矩阵及升级/降级策略。
5. 未知任务结果、重复导入和部分结果包的处理规则。
6. 是否需签名包以防篡改；SHA-256 只检测损坏，不证明发送者身份。
7. Worker 本机秘密提供器格式和权限要求。

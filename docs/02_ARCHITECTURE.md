# 02 系统架构与模块边界

## 1. 文档状态与决策级别

本文件展开既有架构约束。标注“明确约束”的内容不得由实现者自行更改；标注“建议基线”的具体实现选择需要评审。

## 2. 部署拓扑

```text
┌──────────────────────── Windows 主机 ──────────────────────────┐
│ 浏览器 → Vue3 编译静态资源 → FastAPI 管理/API                    │
│                              │                                  │
│         SQLite 元数据 ───────┼────── 任务/数据/结果服务           │
│                              │                                  │
│         本机执行器/CLI ──────┴────── 共享 Python 核心包           │
└──────────────────────────────┬──────────────────────────────────┘
                               │ 任务 ZIP / 结果 ZIP
                      人工经堡垒机传递（第一阶段）
                               │
┌──────────────────────────────▼──────────────────────────────────┐
│ Linux 主机：Docker Worker CLI → 包验证 → 共享核心包 → 本地持久化 │
│                              │                                  │
│                    挂载目录（状态、日志、结果）                   │
└──────────────────────────────────────────────────────────────────┘
```

### 2.1 明确约束

- Windows 是唯一 Web 管理端；默认在 `127.0.0.1:8000` 提供页面和 API。
- Windows 使用 Python/Conda，不需 Docker 或 Node.js 运行时。
- Vue/TypeScript 在构建阶段编译为静态资源；FastAPI 托管构建产物。
- 构建在外网完成；JS/CSS/字体/图标随离线发行包交付，内网无 npm、CDN 或在线 tokenizer 下载依赖。
- Linux 只运行 Docker Worker；不需要浏览器访问 Linux，也不部署 FastAPI 管理端。
- 两端不假设网络互通；第一阶段离线交换标准 ZIP。
- Windows 关机或断网不能影响已在 Linux 启动的任务。
- 两端复用同一套核心 Python Engine、请求构建、指标计算和结果校验源码。
- SQLite 仅用于 Windows 管理端元数据；Worker 结果写其挂载目录。

### 2.2 建议的运行身份和路径

**建议基线：** Windows 数据、附件、任务包和结果包均存于显式配置的应用数据目录，不把用户当前目录作为根路径。Linux 将只读任务输入与可写输出目录分开挂载；运行容器使用非 root 用户，根文件系统只读（若所用依赖允许）。具体目录、UID/GID 和备份位置待部署环境确认。

## 3. 逻辑模块

```text
UI ──HTTP/WebSocket──> API 层 ──> Application Services ──> Domain/Core
                            │             │                   │
                            │             ├── SQLite           ├── Request Builder
                            │             ├── Package Service   ├── Dataset Importer/Reader
                            │             └── Run Coordinator   ├── Engine/Scheduler
                            │                                   ├── Evaluator/Acceptance
                            └── Static Assets                   └── Result Schema

Worker CLI ──> Package Validator ──> Application Services ──> 同一 Domain/Core
                         │                                      │
                         └── Local State/Artifacts <────────────┘
```

| 模块 | 输入 | 输出 | 依赖规则 |
|---|---|---|---|
| Domain 模型 | 已验证字段 | 不可变任务/请求/结果对象 | 不依赖 Web、数据库或操作系统 shell |
| Dataset Importer / Reader | 已确认的数据文件、显式字段映射和附件引用 | 可预览的 TestCase、逐行诊断和受控 Asset | 清单导入与用例导入分开；流式/分批读取；路径受根目录约束；不猜测业务字段 |
| Request Builder / Protocol Adapter | 已审核的 Scenario Profile、TestCase 和本机凭据提供器 | HTTP 请求计划、流式/多步响应事实 | 按场景显式配置；不从组件名猜协议；本地附件与远端 file ID 分离 |
| Engine | 任务快照、请求计划、执行策略 | 事件流、逻辑请求/尝试结果、汇总指标 | 与 FastAPI/UI 解耦；负责并发上限和取消 |
| Evaluator / Acceptance | 请求记录、版本化断言和阈值来源 | 每条断言结果、人工复核状态、准出结论 | 执行与评估分离；HTTP 状态不直接代表业务结论；缺少标准时不得默认 PASS |
| Persistence | 领域事件/结果 | SQLite 或 Worker 本地文件 | 通过接口隔离，不让 Engine 依赖管理 API |
| Package Service | 快照和数据/文件引用 | ZIP 包或解析对象 | 校验路径、大小、版本和哈希；无秘密 |
| FastAPI | HTTP 输入和 UI 请求 | JSON、静态资源、WebSocket 事件 | 仅 Windows 管理端 |
| Worker CLI | ZIP、挂载目录和本机秘密引用 | 本地 Run、日志、结果 ZIP | 不连接管理端，不运行 Web 服务 |
| CaptureSink / ExportService | effect Run 的输入、输出流与产物引用 | 脱敏业务正文、逐条采集记录、效果采集 ZIP | 与通用日志隔离；容量受限；导出不自动上传外网 |
| Protocol Adapter / Metrics | HTTP/SSE 事件、单调时钟与可信 usage | 通用性能事实及适用的 TTFT/ITL/token 指标 | 不用 chunk 数充当 token；不可测时给原因 |

2026-12-05 增补：RequestBinding 明确 DatasetCase 到请求目标字段的映射；WorkloadConfig 区分 effect/performance 与 count/duration；同一 DatasetVersion 可供多次 Run 使用。API/CLI 共享这些服务，不分别实现一套采集和统计逻辑。实体关系和当前缺口见 [12 工作流](12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)。

上传后调用场景还需要 ResponseExtraction、来源可为前序步骤的 StepBinding，以及每逻辑事务独立的执行上下文。Importer 的结构解析/诊断与推荐界面分离，WorkflowRunner 编排串行步骤并传递验证后的变量，Transport 只处理 HTTP/协议事实；Capture 与 Metrics 同时消费步骤和事务事件。多步骤并发、准备阶段/正式阶段的测量边界见 [13 工作流规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)，本地 WorkflowRunner、HTTP 适配器及两种测量范围已实现；推荐界面与协议适配器仍待开发。

模式协调器区分效果与性能：EffectCoordinator 使用有界 RetryPolicy、CheckpointStore 和 ResumePlanner；PerformanceCoordinator 拒绝重试/自动恢复，只记录计划内单次执行事实。检查点由本机或 Worker 持久化适配器承载，不依赖 Windows 在线；效果原始产物、步骤、attempt 和最终用例状态按可恢复顺序提交。默认完整链路与用户调整范围进入快照。规则见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)，本地效果恢复已由 EffectCoordinator + RunStore/SQLite 实现，包含检查点、失败子 Run 和父子来源；Worker 持久化适配仍待开发。

## 4. 依赖方向和代码组织建议

建议依赖方向为 `api/cli → application → domain/core`，持久化适配器和请求传输适配器实现核心定义的接口。核心引擎不导入 FastAPI、Vue、SQLite 驱动的具体实现或平台专用命令。

建议包布局：

```text
src/aiperf/
  domain/          # 任务、请求、数据集、Run、结果模型
  application/     # 创建、启动、取消、导入导出用例
  engine/          # 调度、并发、请求发送、指标、取消
  requests/        # 请求解析、模板、multipart、cURL 导入
  datasets/        # 清单/用例导入、预览、显式映射、Asset 引用和附件流
  validation/      # 版本化评估规则、人工复核和准出执行器
  packages/        # task/result ZIP 协议
  persistence/     # Windows SQLite 与 Worker 本地存储适配器
  api/             # FastAPI 路由、WebSocket、静态文件
  cli/             # 本机 CLI 和 Worker CLI 入口
```

这是目录建议，不要求每个目录首期都成为独立安装包。

## 5. 数据流

### 5.1 Windows 本机运行

用户输入 → API/Pydantic 校验 → 任务快照 → Run Coordinator → 共享 Engine → 请求构建/数据流 → 目标 API → 结果与事件 → SQLite/结果文件 → 页面快照/事件推送。

WebSocket 仅用于展示，不是任务执行的控制通道。断开页面不能取消或破坏任务；客户端重连应先获取 Run 快照，再接收后续事件。

### 5.2 Linux 离线运行

任务配置 → 导出前验证 → task manifest 与内容清单 → ZIP → Worker 安全解包到隔离目录 → schema/哈希/目标/凭据引用检查 → 共享 Engine → Worker 本地结果 → result ZIP → Windows 校验和导入。

Worker 不读取 Windows SQLite、不向 Windows 回连、不依赖管理端心跳。第一阶段不定义执行中实时回传。

## 6. 持久化边界

- Windows SQLite：API 配置（秘密引用除外）、请求定义、数据集元数据、任务版本、Run 索引、导入记录及必要聚合结果。
- Windows 文件存储：数据集源文件、附件、执行日志和导入包，按保留策略管理。
- 效果输入输出产物和逐条记录流式落盘，SQLite 保存索引/状态/版本引用；性能正文默认关闭。效果采集包用于外网评估，与 Worker 回传包和统计报告分别定义。
- Linux Worker：任务快照、状态、结构化结果和日志写入显式挂载目录。是否采用 JSONL、CSV 或 SQLite 由实现复杂度评估，默认建议 JSONL 追加写入加 summary JSON。
- ZIP 是交换格式，不是任一端的数据库备份，也不保证包含 Windows 管理历史。
- 所有时间戳以 UTC 保存，界面本地化显示。

## 7. 状态与故障边界

Task 是配置对象；Run 是一次执行实例。建议 Run 状态：`queued → validating → running → finalizing → completed`；终态还包括 `failed`、`cancelled`、`interrupted`。具体转移见 `03_EXECUTION_ENGINE.md`。

- UI/API 崩溃不应导致正在本机 Engine 执行的任务无记录；实现需明确是同进程任务还是独立本机进程。首期建议同进程后台任务，但重启恢复能力需单独验收。
- Windows 断电时，SQLite 事务保证元数据一致；逐条结果应可恢复到最后成功提交点。
- Worker 容器停止时，已写入的状态和结果保留在挂载卷；默认不承诺正在途中的请求可恢复或恰好执行一次。
- 包校验失败应在发送任何目标请求前终止。
- 目标服务异常仅影响当前 Run，不应损坏其他任务数据。

## 8. 安装和版本兼容

Windows 与 Worker 必须携带可识别的应用版本、Engine 版本、任务 Schema 版本和结果 Schema 版本。任务包应声明最低/最高兼容范围；Worker 在发现不支持的字段或版本时拒绝运行，不应静默忽略影响安全或执行含义的字段。详细格式见 `05_PACKAGE_PROTOCOL.md`。

## 9. 待确认

1. Windows API 是否永远只绑定 loopback；若局域网访问，认证和 TLS 如何提供。
2. Worker 是否支持单机多容器并行，及同一挂载卷的锁策略。
3. 本机 Windows 任务是同进程后台任务还是独立子进程；崩溃恢复目标是什么。
4. Worker 状态文件选 JSONL/SQLite 的最终方案和保留策略。
5. 允许的 CPU、内存、磁盘、文件大小和任务运行时上限。

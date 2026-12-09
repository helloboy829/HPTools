# 文档目录

- [Windows 源码安装与首次验证](WINDOWS_QUICKSTART.md)

| 文件 | 内容 |
|---|---|
| 根目录 `README.md` | 仓库入口与文档导航 |
| `docs/README.md` | 项目总览、最终架构决策、Codex 阅读顺序 |
| 根目录 `AGENTS.md` / `docs/AGENTS.md` | 项目级入口和详细 Codex 开发约束 |
| `docs/CODEX_FIRST_PROMPT.md` | 可直接交给 Codex 的启动提示词 |
| `docs/01_PRODUCT_REQUIREMENTS.md` | 产品目标、用户流程、功能需求、范围和术语 |
| `docs/02_ARCHITECTURE.md` | 部署拓扑、模块边界、数据流和故障边界 |
| `docs/03_EXECUTION_ENGINE.md` | 并发模型、执行语义、指标、状态和错误分类 |
| `docs/04_DATASET_AND_REQUESTS.md` | 数据集、文件、请求构建、cURL 导入和 Dify 工作流 |
| `docs/05_PACKAGE_PROTOCOL.md` | 任务包/结果包目录、字段、校验和兼容规则 |
| `docs/06_API_AND_UI.md` | Web API、WebSocket 事件、页面与交互要求 |
| `docs/07_DEPLOYMENT_OFFLINE.md` | Windows/Linux 部署、离线依赖、升级和运维 |
| `docs/08_SECURITY_AND_RELIABILITY.md` | 凭据、目标授权、文件安全、错误处理和恢复 |
| `docs/09_ROADMAP_AND_ACCEPTANCE.md` | 分期交付、验收门槛和测试矩阵 |
| `docs/10_SOURCE_WORKBOOK_NOTES.md` | 源工作簿核验流程、字段映射和导入约束 |
| `docs/11_REAL_PROJECT_PATTERN_ANALYSIS.md` | 本机真实评测项目抽查、对象边界澄清和待确认项 |
| `docs/12_EFFECT_AND_PERFORMANCE_WORKFLOW.md` | 2026-12-05 用户澄清、离线页面、批量效果采集、数据复用、按量/时长压测、AI 指标 |
| `docs/13_REQUEST_IMPORT_AND_WORKFLOWS.md` | 通用 cURL/智能推荐、方言与诊断、上传 ID 关联、上下文隔离、多步骤性能范围 |
| `docs/14_MODE_POLICIES_AND_RECOVERY.md` | 效果有界重试、断点/失败续跑、性能单次执行、默认完整链路与可调范围 |
| `docs/15_PARALLEL_DEVELOPMENT.md` | 历史并行分工；用户已改为 Codex 全部接手，顶部注明生效变更 |
| `docs/development/unified-execution-delivery.md` | 统一工作流、效果恢复、性能调度与 CLI 的实现范围及验证证据 |
| `docs/development/capture-report-delivery.md` | 采集 ZIP 1.3、独立校验、历史统计与 Run 采集配额的实现和验证 |
| `docs/development/web-history-delivery.md` | Windows 本机执行、运行报告、离线安装与验收边界 |
| `examples/local-execution/README.md` | 当前可运行的本地配置、上传后调用、重试/续跑及性能示例 |
| `examples/offline-ai-components/README.md` | 相对目录、cURL、JSONL 与显式绑定的脱敏示例 |

### 协议 Schema

`schemas/1.0/` 保留历史草案；`schemas/1.1/` 是面向 effect/performance、count/duration 和业务产物引用的新草案，尚无运行时包服务支持。详见 [`docs/05_PACKAGE_PROTOCOL.md`](05_PACKAGE_PROTOCOL.md)。

`schemas/1.2/` 定义可执行任务包 Schema；只读校验及 Windows CLI 导出已实现。Linux Worker、结果包/导入和跨端验收仍未交付，Linux Worker 按二期推进。`examples/offline-ai-components/policies/` 提供示例参数，数值不是产品默认值。

`schemas/1.3/` 是已实现的独立效果采集协议 `aiperf-capture`，附 manifest/record/attempt/step Schema；包含数据和产物，不是可执行任务包，也不代表 Worker 已交付。

- [Windows 工作台、数据集与效果恢复](16_WEB_WORKBENCH_AND_DATASETS.md)
- [流式 AI、Tokenizer 估算与 CV 指标](17_STREAMING_TOKEN_AND_CV_METRICS.md)

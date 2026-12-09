# 09 路线图与验收标准

## 1. 目的和状态

本文件把 `docs/AGENTS.md` 的建议开发顺序细化为可交付阶段和验收门槛。阶段中的验收是工程基线建议；业务规模、目标环境和安全制度相关的数值需在 M0 评审时确认。阶段完成不能只以页面可打开或 HTTP 200 作为证据。

2026-12-05 用户澄清已纳入：批量效果输入输出采集/带出评估、同数据集循环的按量/时长性能测试、离线 Vue 和适用 AI 指标。M2–M9 必须覆盖这些要求；旧计划中的已勾选条目不等于新范围完成。优先顺序为输入/绑定 → 效果采集闭环 → 两种性能停止条件/指标 → 页面 → Worker/离线交付，详见 [12 工作流](12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)。

用户进一步确定效果有界重试/断点/失败续跑，性能禁重试/不评答案，默认完整链路且可由用户切换范围，并接受单用例诊断、受限轮询与输出文件等建议。M4/M5 应先保证效果产物与检查点可恢复，再做性能闭环；详见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)。

## 2. 阶段交付

### M0：需求基线和风险关闭

**交付：** 文档清单、术语表、明确约束/建议基线/待确认项、源工作簿样例和目标环境信息清单、架构/ER/包 Schema 初稿、功能优先级、验收责任人。

**退出条件：** P0 安全、数据、执行语义和协议问题已确认或明确标记为实现阻塞项；不存在被误称为已确认的临时决定；所有专题文档可在仓库定位。

### M1：可运行基础骨架

**交付：** Python 3.11+ 包结构、配置和应用根路径、结构化日志/脱敏、错误码、基础领域模型、依赖锁、测试入口。

**验收：** 在 Windows 测试中文路径、空格和反斜杠；运行不依赖当前工作目录；UTC 序列化可往返；秘密字段脱敏测试通过；Engine 包不导入 FastAPI。

### M2：请求定义与 cURL 导入

**交付：** 请求/步骤模型、JSON/表单/文本/multipart 请求构建、样例 cURL（续行、--location 意图）草稿、显式 RequestBinding/预览和业务校验模型。

**验收：** 支持样例请求可被本地 mock server 捕获并与预期 method/header/body 对比；cURL 命令注入样例不会执行；无法支持的选项给出诊断；请求 schema 校验拒绝缺失/非法字段。

新增验收：一个 question 显式替换两个目标字段；带点属性按字面处理；weather/holidays 字符串 JSON 不自动转型；导入 --location 不直接启用跨主机重定向。

通用导入与多步新增验收：不同 cURL 结构按版本化支持矩阵导入/诊断，推荐映射经确认保存；两条请求能配置“上传 → 响应提取 → 绑定业务请求”，而非硬编码某个 /id 或 Dify 版本。详见 [13 规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)。

### M3：数据集、附件和映射

**交付：** 明确区分组件登记、可执行用例导入和 API 附件；对获批的用例格式提供版本、预览、显式字段映射、Asset 存储和流式读取。组件登记首版可手工维护；若获批导入组件清单，再通过独立映射流程导入。XLSX 工作簿解析格式需单独批准，不能由 XLSX 附件上传要求推导。

**验收：** 错误能定位到行/字段；大文件不整体读入内存；中文文件名、重复名和跨平台路径可处理；附件哈希可验证；越界路径拒绝；历史 DatasetVersion 不被修改覆盖。

**当前进度说明：** Reader v1 已覆盖 CSV、JSON 数组和 JSONL 的增量读取、基本用例字段保留、重复 ID/行结构诊断以及明确附件路径的根目录约束。AssetStore 基础层支持单文件必填上限、流式 SHA-256、内容寻址去重、原子提交及完整性校验。数据集预览 v1 已支持有限样本、lookahead `has_more`、原始顶层字段类型观察、CSV 表头保留和安全诊断；它不计算全量记录数或源哈希，也不执行字段语义猜测。显式字段映射 v1 已支持 JSON Pointer 投影、必填/可选字段、未映射字段策略和映射诊断，但只有内存模型。本地 DatasetCatalog、来源文件保存和可选 revision 已有 Windows 页面/API；工作台支持 CSV/JSON/JSONL 的导入、预览和编辑，工作流编辑页提供人工采用的字段映射建议。仍缺 XLSX/清单导入、组件/来源元数据更完整管理、MIME/总量级配额、跨 Dataset/Asset 引用生命周期与保留/清理策略。此项属于剩余运维/格式扩展，不影响当前 CSV/JSON/JSONL 工作流闭环。

### M4：统一核心 Engine

**交付：** 效果一次逻辑遍历、有界重试/检查点/失败续跑；性能固定并发 + count/duration 二选一且禁止重试、数据循环、超时/取消/到时收尾、真实 HTTP/流式协议、逐请求落盘、通用/可测 AI 指标和 Run 状态机。

**当前进度说明：** 旧固定请求数回调 Runner 保持原行为；新的本地协调器已接通工作流/数据集/真实 HTTP，支持效果输入输出与 attempt/step 持久化、有界重试、快照/产物校验续跑、失败子 Run，以及性能 count/duration 循环、事务超时、有界收尾、两种测量范围与基础计数/事务吞吐。新增采集包 1.3、性能百分位/历史汇总与 Run 输入输出字节配额。SSE Profile、TTFT、Token 计数来源/估算与吞吐报告已接通；CV 显式图片/帧/像素及响应字节事实已接通。仍缺跨 Run 合并导出、全盘容量/保留/孤儿文件清理、负载生成端开销校准和目标特定 SSE/异步协议适配；这些不应与已实现的指标能力混为一谈。详见[执行层交付](development/unified-execution-delivery.md)和[采集与报告交付](development/capture-report-delivery.md)。

**验收：** 服务端拒绝 concurrency=0 和 >100；同时在途事务不超过设置值；逻辑事务数可核对；传输/HTTP/业务错误区分正确；取消后不再派发新任务；超时和失败不会丢失已完成结果；统计边界符合冻结公式。

新增验收：100 条 count=300 恰好三轮且保留 case/cycle 关联；duration 截止后不派发，收尾有时限与记录；无 expected 仍能采集；阻塞/快速/失败请求、空数据集均有确定行为。blocking 的 TTFT 为不可测，SSE 心跳不触发 TTFT；缺少可信 usage 不填伪 token 指标；响应缓存上限不能使完成时间提前。

上传工作流验收：并发乱序返回仍使用本事务 file_id；上传/提取失败阻止当前后续步骤并保留 skipped 原因；多文件顺序稳定。300 个成功两步事务是 600 次 HTTP，失败时按实际执行计数；端到端/仅调用的准备阶段、事务耗时、TTFT 起点分别核对。

模式与恢复验收：100 条效果用例重试后仍是 100 条逻辑结果，所有 attempts 保留；中断重启跳过完整成功项、剩余预算不重置、并发续跑不重复派发、导出失败只修本地产物。失败重跑保留父子来源；性能所有层单次尝试，不补成功数、不评 expected/语义，不自动续压。默认完整链路，切换仅调用后准备与正式窗口分开。

### M5：校验、结果模型与报告

**交付：** 版本化结果 Schema、校验结果、统计摘要、分页明细、效果输入/输出产物与采集包、报告数据模型。

**验收：** 执行失败与效果答案评估分开；性能不检查内容正确性，未做效果评估保持未评估。100 条效果用例可导出 100 条逻辑结果及全部尝试历史，含失败/恢复来源和有效输出选择，业务输入输出/字符串 JSON 可由独立外网脚本读取。容量超限/缺失明确标记，无凭据；通用报告不夹带正文。percentile/执行成功率有固定向量，空样本和未完成 Run 有确定展示。

**当前进度说明：** 效果采集 1.3 的 manifest/record/attempt/step Schema、导出与独立校验已实现；CLI 可重建效果汇总及性能事务时延/吞吐，准备阶段单列。缺失/损坏产物默认拒绝导出，显式部分导出保留事实。跨 Run 合并、报告页面及完整跨端结果协议仍未交付，M5 仅部分完成。

### M6：Windows 管理端

当前 Windows 页面已支持数据集导入/预览/编辑与可选 revision，多 cURL 文档候选导入，多步骤工作流/托管附件配置，显式字段映射建议，效果重试策略、失败/未完成项与手选用例子 Run，以及 SSE/Tokenizer/CV profile 配置和报告。API/页面逻辑已有本地测试与 Vue 构建验证；本机任务包下载已实现。干净 venv 的 wheelhouse 离线安装和打包静态资源 smoke test 已完成；但真实 Edge/Chrome GUI 全流程验收受浏览器 origin 授权门阻止，严格断网的独立干净 Windows 机器验收仍未完成。

**交付：** FastAPI、SQLite、离线 Vue 静态资源、cURL/数据目录或 ZIP 导入、字段绑定预览、效果采集与下载、同数据集性能任务、次数/时长切换、运行/取消页面。

**验收：** 可按用户旅程创建任务并查看结果；后端限制能阻止恶意客户端提交 >100 并发；断开 WebSocket 不影响执行；服务重启后历史记录按批准的恢复目标可见；Windows 运行不需要 Docker/Node.js 运行时。

无公网/Node/CDN 的干净 Windows 上完成页面加载和两类 Run 操作；超时、时长收尾、采集完整性和不可测指标有明确提示，模板可下载。

效果页面支持配置重试、继续未完成、失败项/所选用例重跑、attempt 历史；性能界面及服务端同时拒绝重试/自动续跑与答案内容校验。单用例调试与正式压测分开，效果耗时不成为评分目标。

### M7：标准包协议和 CLI

**交付：** 版本化 Schema、只读任务包预检、Windows 本机任务包导出 CLI；效果采集包 1.3 独立于可执行任务包。结果包/导入与人工传输说明仍待完成。

**验收：** 导出的 1.2 包须在发布前通过预检；修改任一文件可被散列校验发现；Zip Slip、超限 ZIP、重复路径、大小写碰撞和未知主版本被拒绝；凭据值不进入包。完整 Worker round-trip 与重复导入幂等不属于本批验收。

**当前进度说明：** 本地执行/恢复 CLI、效果采集 ZIP 1.3、任务包 1.2 只读预检及 Windows `export-task` CLI 已实现并有本地测试覆盖。Windows CLI 与页面任务包导出均已完成。结果包生成/导入幂等和跨平台往返未交付；Worker/结果交换部分按用户决定移入二期，故 M7 的结果交换范围暂不作为一期验收项。Linux Worker 明确列入二期，不作为本期验收门槛。

### M8：Linux Docker Worker（二期）

**交付：** 独立 Worker CLI、容器镜像、挂载目录、秘密引用、本地状态/结果、结果包导出。

**验收：** Worker 不启动 Web 管理端且无 Windows 回连；隔离网络下能执行批准目标；Windows 关机后任务仍运行；容器停止后已持久化数据存在；任务状态、Engine/Worker 版本及结果可被 Windows 导入。

### M9：离线交付和跨平台验收

**交付：** Windows 离线包、Linux 镜像归档、依赖锁和哈希/SBOM、安装升级/回滚/备份说明、签署验收记录。

**验收：** 在无公网环境从干净机器安装；启动、导入、执行和结果导出不拉取在线依赖；Windows 和 Linux 同一 Engine 构建标识一致；备份恢复演练通过；依赖与安全扫描问题有处理结论。

### 后续阶段：自动传输

仅在堡垒机支持方式、MFA/审批、凭据保管、命令限制和审计均有明确方案后单独立项。不得作为首期 Worker 运行的依赖。

## 3. 验收测试矩阵

| 测试层 | 覆盖内容 | 通过证据 |
|---|---|---|
| 单元测试 | 模型、变量、指标公式、状态机、错误分类、Schema | 固定测试向量和明确断言 |
| 请求构建集成 | JSON、表单、文本、multipart、多文件、工作流变量 | Mock HTTP 服务收到的请求与预期一致 |
| 数据文件集成 | CSV/JSON/JSONL/XLSX（按批准清单）、附件引用和流式处理 | 规范化导入结果、行数、哈希、内存/流行为记录 |
| 管理 API 集成 | 校验、创建任务、启动/查询/取消、分页 | HTTP 输入输出和持久化状态匹配 |
| 包协议测试 | task/result 正常包和损坏/攻击样例 | 对照 Schema、校验错误码和 round-trip 结果 |
| Worker 集成 | 离线解包、秘密缺失、执行、状态落盘、导出 | 容器日志、挂载文件和导入后结果 |
| 跨平台测试 | Windows 与目标 Linux 上路径、请求模型、Engine、统计 | 两端相同协议样例与固定指标向量一致 |
| 安全测试 | 脱敏、路径穿越、ZIP 炸弹、cURL 注入、目标校验 | 所有恶意样例被阻止且无目标请求发出 |
| 运维测试 | 离线安装、升级、回滚、备份恢复、磁盘不足 | 按手册记录的完整演练结果 |

具体性能压力测试本身也需要定量门槛，但当前没有目标硬件、API 响应规模和期望吞吐数据，因此暂不填任意数值。

## 4. 首期发布门槛

首期发布前至少满足：

1. 产品和安全 P0 待确认项有负责人结论。
2. 效果遍历、性能 count/duration/循环/收尾语义、指标适用条件/公式和错误分类冻结。
3. Windows 本机执行与 Linux Worker 确认复用同一核心版本。
4. ZIP 输入校验、路径防护、包版本和重复导入行为稳定。
5. 所有秘密/敏感字段日志测试通过。
6. Windows 与 Linux 离线安装均已在干净环境实际验证。
7. 备份恢复、Worker 中断和结果包回传完成演练。
8. 用户手册说明目标授权、人工堡垒机传输和结果解释方式。

## 5. 需求追踪矩阵建议

实现时维护从需求到代码和测试的映射：

| 需求 ID | 实现模块 | 测试 ID | 状态 | 评审决定/版本 |
|---|---|---|---|---|
| FR-015 并发硬上限 | Engine、协调器；API/Worker 待开发 | `test_execution_config` / `test_performance_execution` | 本地核心已校验 1..100 | API/Worker 未交付 |
| FR-006 真实文件上传 | AssetStore、Transport、Workflow | `test_effect_execution` / `test_http_transport` | 本地已实现并以 mock HTTP 验证 | 真实目标需授权 |
| FR-013 结果包导入 | Package Service、SQLite | PKG-IMPORT-* | 未开始 | 待协议冻结 |
| FR-021 效果采集/导出 | ResponseCapture、packages | `test_capture_packages` / `test_capture_cli` | 单 Run 采集 1.3 已实现 | 跨 Run 合并后续 |
| FR-022 数据与请求绑定 | Dataset Reader、StepBinding、WorkflowEditor | `test_workflow_runner` / `test_web_workflow_jobs` | 显式绑定、预览与建议已实现 | 建议仍须用户确认 |
| FR-023 按量/时长循环 | PerformanceCoordinator | `test_performance_execution` | 本地 count/duration 循环已实现 | 已测试收尾与取消 |
| FR-024 AI 指标 | Protocol Adapter、Metrics | METRICS-AI-* | 未开始 | 按协议能力提供 |
| FR-025 离线页面 | Static Build、FastAPI | OFFLINE-UI-* | 未开始 | Vue 运行时不需 Node |
| FR-026 上传后调用 | Extraction、StepBinding、WorkflowRunner | `test_workflow_runner` / `test_effect_execution` | 本地执行已实现 | 每事务上下文隔离 |
| FR-027 通用/智能导入 | Importer、Diagnostics、Mapping UI | `test_curl_import` / `test_web_workflow_jobs` | 多 cURL 文档候选、诊断与确定性字段建议已实现 | cURL 支持矩阵仍是受限子集；不执行 Shell |
| FR-028 效果重试/性能单次 | RetryPolicy、Effect/PerformanceCoordinator | `test_effect_execution` / `test_performance_execution` | 本地已实现 | 性能不补成功数 |
| FR-029 效果恢复/失败续跑 | RunStore、EffectCoordinator、CLI | `test_effect_execution` / `test_local_cli` | 本地已实现 | 成功项不重复，保留历史 |
| FR-030 默认完整链路可调 | PerformanceConfig/Coordinator、WorkflowEditor、reporting | `test_performance_execution` / `test_web_workflow_jobs` / `test_reporting` | 本地执行、任务配置 UI 与报告已实现 | `end_to_end` 默认，`call_only` 可选 |
| FR-031 单用例/异步/输出文件 | Diagnostics、ProtocolAdapter、ArtifactSink | COMPONENT-FLOW-* | 真实协议适配未实现 | 需用用户提供的真实接口契约定义轮询/下载 |

表格中的 `test_*` 对应 `tests/unit/` 实际模块；其余大写测试 ID 仍是建议。执行证据和平台限制见阶段交付说明，不能据此把未交付的 API/Worker 标为完成。

## 6. 变更管理

- 架构约束的修改需同步更新 `docs/README.md`、`docs/AGENTS.md`、相关专题规格和迁移/验收计划。
- 数据/包 Schema 变化必须提升版本或提供兼容迁移，不能只改文档字段。
- 对“建议基线”的正式决定记录批准人/日期/理由；被否决的选项不继续作为运行行为。
- 新增 P0 要求时应同步评估里程碑、风险和验收测试。

## 7. 待确认

1. 每阶段是否需要业务签字，签字人和验收环境是什么。
2. 性能验收使用的硬件、目标 API、并发、运行时和误差范围。
3. 跨平台结果可比性的允许差异和 Engine 版本锁定策略。
4. 数据保留、备份恢复、停机恢复的目标数值。

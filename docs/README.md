# AI-PERF：离线 AI 组件效果采集与性能测试平台

> 本目录是交给 Codex 阅读和执行的项目需求、架构、接口、数据格式、部署与验收基线。
> 目标不是生成一份概念 Demo，而是实现一个能在受限内网环境中长期使用的工具。

## 1. Codex 首先阅读什么

按以下顺序完整阅读，不要只读本文件：

1. 根目录 `AGENTS.md` 与 `docs/AGENTS.md`：项目入口和 Codex 开发约束。
2. `docs/01_PRODUCT_REQUIREMENTS.md`：产品目标、用户流程、功能范围。
3. `docs/02_ARCHITECTURE.md`：最终部署架构和模块边界。
4. `docs/03_EXECUTION_ENGINE.md`：压测模型、并发、指标、事务定义。
5. `docs/04_DATASET_AND_REQUESTS.md`：数据集、文件、多文件、curl、请求构建。
6. `docs/05_PACKAGE_PROTOCOL.md`：Windows 与 Linux 的离线任务包/结果包协议。
7. `docs/06_API_AND_UI.md`：管理端 API 与网页页面要求。
8. `docs/07_DEPLOYMENT_OFFLINE.md`：Windows Conda、Linux Docker、离线依赖交付。
9. `docs/08_SECURITY_AND_RELIABILITY.md`：凭据、文件安全、错误处理、恢复。
10. `docs/09_ROADMAP_AND_ACCEPTANCE.md`：分期开发、验收标准和测试清单。
11. `docs/10_SOURCE_WORKBOOK_NOTES.md`：源工作簿核验流程、字段映射和导入约束。
12. `docs/11_REAL_PROJECT_PATTERN_ANALYSIS.md`：真实项目模式抽查及其对数据、组件配置、评估和运行快照的影响。
13. `docs/12_EFFECT_AND_PERFORMANCE_WORKFLOW.md`：2026-12-05 用户澄清、离线 Vue、cURL 批量参数化、输入输出采集与按次数/时长性能测试。
14. `docs/13_REQUEST_IMPORT_AND_WORKFLOWS.md`：通用/智能导入边界、不同 cURL 方言、上传 ID 提取与后续绑定、每事务隔离和多步测量范围。
15. `docs/14_MODE_POLICIES_AND_RECOVERY.md`：效果重试/检查点/失败续跑，性能禁重试/不评答案，默认完整链路与可调范围。
16. `docs/15_PARALLEL_DEVELOPMENT.md`：Codex/Claude Code 首批并行任务、文件归属、接口和交付标准。

> 当前仓库没有一份已确认的权威《AI组件测试对象清单》。本机项目资料目录中有多份项目专属清单和测试工具包，代表性结构已在第 12 项记录；这些样本不能代替用户确认的统一模板。其余未有来源依据的设计均以“建议基线”或“待确认”标明。

## 2. 产品一句话定义

AI-PERF 是面向离线内网 AI API / AI 组件的跨平台测试工具。效果模式从 cURL 草稿和批量数据采集逐条业务输入输出，导出供外网评估；性能模式复用同一数据集，支持按请求数或持续时间执行。用户通过 Windows 浏览器管理任务，也可经堡垒机人工传包到 Linux Docker Worker 独立执行，再回传结果。

当前已有本地 Python CLI：多步骤绑定/提取与真实 HTTP、效果采集/重试/续跑、性能 count/duration 与两种测量范围。效果采集 ZIP 1.3、独立校验、只读汇总/性能百分位和 Run 采集字节配额也已实现，见[采集与报告交付](development/capture-report-delivery.md)。Windows 本机页面已支持 cURL 导入、编辑、授权试发、单步骤 JSON 正文的批量数据映射与预览，以及保存、执行本机效果和性能任务。效果任务可配置 JSON 业务状态检查，可查看报告并导出采集明细。页面多步骤编排、可执行任务/结果 ZIP 和 Worker 待开发。使用方式见[Windows 本机交付](development/web-history-delivery.md)，批量和多步骤 CLI 配置见[本地示例](../examples/local-execution/README.md)。

效果关注结果，支持可配置重试、断点和失败续跑；性能只记录真实请求情况，禁止自动重试及答案质量检查。多步性能默认完整链路，也可由用户配置仅业务调用。本地执行使用独立版本配置，不宣称兼容既有 ZIP 协议草案；跨端协议缺口仍见第 15 项。

## 3. 最终架构决策（不可擅自改成其他方案）

- Windows 是唯一的 Web 管理端：Python + Conda 启动 FastAPI，浏览器访问 `http://127.0.0.1:8000`。
- Windows 本机同时可以执行压测任务。
- Linux 不部署 Web 管理端，不要求本地浏览器能访问 Linux。
- Linux 仅部署 Docker Worker，通过 CLI 接收任务包、执行任务、导出结果包。
- Windows 与 Linux 不假设网络互通；第一期采用离线任务包双向传输。
- 文件传输路径为人工经堡垒机 SSH/SFTP 上传、下载；自动化 SSH/SFTP 是后续阶段，必须适配堡垒机审批/MFA/命令限制。
- Windows 与 Linux 必须共用同一套 Python 核心压测引擎、请求构建、指标计算和结果校验代码。
- 两端独立运行：Windows 关机、断网后，Linux 已启动的任务仍能继续执行并在 Linux 本地保存结果。
- 第一阶段默认并发上限 100，必须可配置并有硬上限保护；不能默认无限并发。
- 不引入 Redis、Kafka、Celery、Ray、MySQL 等非必要基础设施。
- Web 前端使用 Vue3/TypeScript 开发，但最终编译为静态文件，由 FastAPI 提供；Windows 运行时不需要 Node.js。
- Vue 在外网构建；HTML/JS/CSS/图标/字体全部随包离线交付，不使用 CDN、在线资源或运行时 npm。
- Windows 运行不需要 Docker；Linux 运行依赖 Docker。

## 4. 核心产品流程

### Windows 本机执行
粘贴 cURL -> 检查请求草稿/凭据引用 -> 导入相对目录或数据/附件 ZIP -> 显式绑定字段并预览 -> 效果测试遍历用例 -> 保存并导出业务输入输出采集包 -> 在外网评估。

从同一 DatasetVersion 创建性能任务 -> 选择请求数（如 300）或时长（如 600 秒）-> 配置并发/超时 -> 循环用例执行 -> 保存通用指标与可测的 AI 指标。TTFT 需流式协议证据；blocking 耗时不能替代。

### Linux 执行
（二期）创建任务 -> 选择 Linux -> 校验任务配置与数据集 -> 导出任务 ZIP -> 经堡垒机上传 Linux -> Linux Worker 校验并执行 -> 生成结果 ZIP -> 经堡垒机下载 -> Windows 导入结果 ZIP -> 统一报告展示。本期已有 Windows CLI 任务包导出，但尚无 Linux Worker 或结果包导入。

## 5. 当前明确的边界

- 工具负责发送请求、测量性能、检查可配置的业务成功条件；不自动理解所有 AI 输出是否正确。
- AI 输出质量的深度评估（LLM-as-a-judge、OCR、语义评分）不是第一期默认能力。第一期先提供可配置规则和人工核验字段。
- 效果模式完整保存去凭据后的业务输入输出并支持带出评估，是首期能力；性能模式默认保留轻量事实。不能用“默认不保存正文”阻断效果采集。
- 性能首期支持固定并发下按请求数或持续时间停止；固定 RPS、阶梯负载仍为后续。时长到点停止派发及收尾规则见执行引擎规格。
- 对 PDF/Word/Excel/图片的压测，必须保留真实文件上传链路。除非用户明确选择“预处理文本模式”，否则不得将 PDF 转成文本后替代原始文件上传。
- “解析文件格式”首先是文件识别、校验、预览、字段映射和用例关联，不等于一定要 OCR 或抽取全部正文。
- 任务包中不得明文保存真实 Token、Secret Key、HMAC 密钥等凭据。
- 目标 API 地址由用户显式配置；不能自动扫描网段或对未知目标发起压力测试。

详细要求见 [`01_PRODUCT_REQUIREMENTS.md`](01_PRODUCT_REQUIREMENTS.md) 至 [`14_MODE_POLICIES_AND_RECOVERY.md`](14_MODE_POLICIES_AND_RECOVERY.md)。明确用户要求优先于历史计划里的固定请求数和全模式禁重试范围；具体字段和算法建议不冒充已确认或已实现。

## 6. 给 Codex 的首轮任务

先阅读全部文档，输出：
1. 需求理解摘要；
2. 模块依赖图；
3. 建议的仓库目录结构；
4. 数据库 ER 草图；
5. 关键数据模型；
6. 分阶段实施计划；
7. 文档中存在的冲突、缺失和需要用户确认的问题。

不要一开始就生成一大坨代码。确认设计后，先搭建可运行骨架和自动化测试，再按阶段开发。不得悄悄改变本文档中的架构决策。

- [Windows 工作台、数据集与效果恢复](16_WEB_WORKBENCH_AND_DATASETS.md)
- [流式 AI、Tokenizer 估算与 CV 指标](17_STREAMING_TOKEN_AND_CV_METRICS.md)

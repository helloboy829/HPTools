# AI-PERF

<p align="center">
  <img src="icon/logo.png" alt="AI-PERF logo" width="180">
</p>

AI-PERF 是面向离线内网 AI API / AI 组件的效果采集与性能测试平台。目标是通过 cURL 请求草稿和批量数据，采集输入输出供带出评估，并复用数据按请求数或持续时间压测。Windows 提供本机页面和执行能力，Linux Docker Worker 与结果包交换规划为二期，当前未交付。

**当前状态：** 已有数据读取/映射、附件存储、cURL 单命令导入、真实 HTTP、多步骤绑定/提取、效果输入输出落盘/有界重试/续跑/失败子 Run、性能按次数或时长循环及两种测量范围，并提供 Python CLI。见[可运行配置示例](examples/local-execution/README.md)和[执行层交付说明](docs/development/unified-execution-delivery.md)。效果采集 ZIP 1.3、独立包校验、历史统计/性能百分位和 Run 采集字节配额已接通，见[采集与报告交付说明](docs/development/capture-report-delivery.md)。当前优先交付 Windows（源码安装与启动步骤见 [Windows 快速开始](docs/WINDOWS_QUICKSTART.md)；仓库尚非双击安装包）。本机页面可选择工作区中的 JSON 配置，确认目标后启动或停止效果与性能测试，续跑效果采集，并查看 Run 历史与报告。效果报告可查看逐用例输入输出，支持导出 Excel、JSON 和 ZIP 采集包。「请求调试」支持单条 cURL 与多命令文档候选导入、编辑和试发，也可从 CSV、JSON 或 JSONL 数据显式绑定字段并保存批量/多步骤任务；多步骤工作流支持托管附件、前序响应提取与后续绑定。效果任务可按 JSON 响应字段识别业务失败。页面已支持多步骤编排与 SSE 流式 Profile 配置；工作流本地预览会给出需人工采用的字段映射候选；性能 Run 可呈现 TTFT、Token 计数来源/估算范围、生成窗 Token/s 和不可测原因。Profile 按步骤进入任务及 Run 快照；工作区可登记离线文本 Tokenizer Profile 并按模型别名自动匹配。精确计数需安装可选 `model-tokenizers` 依赖并提供本地资源（见 [离线依赖锁](requirements/windows-py311-web-tokenizers.txt)）；缺少运行库或匹配资源时显示带范围的通用估算。项目未内置常见模型词表。CV 性能步骤可配置并报告显式数据集图片/帧/像素/输入字节及实际响应字节/完整性；视觉 Token 和专属预处理器仍未实现。真实内网协议精度仍需按已验证接口/离线资产适配；已提供可执行任务包 1.2 的只读校验和 Windows 本机 `export-task` CLI 及“本机测试”页面离线任务包下载；结果包/导入与 Linux Worker 尚未交付，其中 Linux Worker 按计划放在二期。

## 文档入口

- [Windows 从 GitHub 拉取到首次启动/验证](docs/WINDOWS_QUICKSTART.md)

- [项目需求、架构与工作流总览](docs/README.md)
- [Codex 开发约束](docs/AGENTS.md)
- [文档目录](docs/INDEX.md)
- [产品需求规格](docs/01_PRODUCT_REQUIREMENTS.md)
- [系统架构](docs/02_ARCHITECTURE.md)
- [执行引擎](docs/03_EXECUTION_ENGINE.md)
- [数据集与请求构建](docs/04_DATASET_AND_REQUESTS.md)
- [任务包/结果包协议](docs/05_PACKAGE_PROTOCOL.md)
- [管理端 API 与 UI](docs/06_API_AND_UI.md)
- [部署与离线交付](docs/07_DEPLOYMENT_OFFLINE.md)
- [安全与可靠性](docs/08_SECURITY_AND_RELIABILITY.md)
- [路线图与验收](docs/09_ROADMAP_AND_ACCEPTANCE.md)
- [一期收尾验收复核](docs/development/unified-execution-delivery.md#一期收尾验收复核2026-12-09)
- [源工作簿适配说明](docs/10_SOURCE_WORKBOOK_NOTES.md)
- [真实项目模式分析](docs/11_REAL_PROJECT_PATTERN_ANALYSIS.md)
- [效果采集、数据复用与性能工作流](docs/12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)
- [通用 cURL 导入与上传后调用工作流](docs/13_REQUEST_IMPORT_AND_WORKFLOWS.md)
- [效果重试/续跑与性能单次策略](docs/14_MODE_POLICIES_AND_RECOVERY.md)
- [相对目录与脱敏数据示例](examples/offline-ai-components/README.md)
- [效果采集协议 1.3（已实现）](schemas/1.3/)
- [任务/结果 ZIP 协议 1.0 历史草案](schemas/1.0/) / [1.1 新需求草案](schemas/1.1/)
- [1.2 可执行任务包 Schema 与 Windows CLI 说明](schemas/1.2/)（Linux Worker 与结果包为二期/后续范围）

## 核心架构边界

- Windows 是唯一 Web 管理端；FastAPI 提供 API 和 Vue 编译后的静态资源。
- Windows 使用 Python/Conda，可在本机运行任务；运行时不依赖 Docker 或 Node.js。
- Vue 在外网构建为 HTML/JS/CSS，随离线包交付；内网页面不依赖 CDN、在线字体、npm 或公网服务。
- Linux 只运行 Docker Worker，不部署 Web 管理端。
- Windows 与 Linux 共用同一套核心 Python Engine。
- Windows 本机任务导出优先交付；Linux Worker 属于二期，届时通过标准 ZIP 任务包/结果包离线交换，不依赖两端网络互通。
- 第一阶段并发硬上限为 100；自动 SSH/SFTP 传输属于后续阶段。
- 效果测试逐条采集并导出脱敏业务输入输出；性能测试复用数据，支持请求数/持续时间二选一停止。
- 本地 CLI 已支持效果有界重试/续跑/失败子 Run；性能不重试、不评价答案内容，默认完整链路，也可显式配置准备步骤与 ID 有效期后仅测业务调用。页面已支持运行/续跑效果采集、按失败/未完成/所选用例创建子 Run；Windows 页面任务包导出已交付，跨端结果包和 Linux Worker 留待二期。
- TTFT、ITL、token 吞吐量按协议能力和可信计数提供，blocking 接口不以完整响应耗时冒充 TTFT。
- 真实凭据不能进入普通配置导出、任务包、日志、错误明细或报告。

## 文档状态

`docs/01_*` 至 `docs/14_*` 是规格基线，已按用户说明同步更正，包含通用导入、多步骤、效果重试/恢复与性能单次策略；具体工程策略仍明确区分“建议基线”和“待确认”。历史实施计划只说明当时的代码范围。源工作簿尚未随当前目录提供，因此 `docs/10_SOURCE_WORKBOOK_NOTES.md` 不声称掌握其真实表头或字段。

## 本地开发

需要 Python 3.11 或更高版本。开发环境先安装项目依赖；HTTP 集成测试使用 aiohttp，仅访问本地测试服务：

```sh
python -m pip install -e .
```

离线环境需预先准备匹配平台的依赖文件，使用 `--no-index --find-links` 安装，详见[部署说明](docs/07_DEPLOYMENT_OFFLINE.md)；上述开发安装命令不代表离线发行包已可用。

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests/unit -v
```

POSIX shell:

```sh
PYTHONPATH=src python -m unittest discover -s tests/unit -v
```

## Windows 本机执行与报告

源码克隆的完整 Windows 环境、首次启动和安全验证步骤见 [Windows 快速开始](docs/WINDOWS_QUICKSTART.md)。开发环境在仓库根目录构建页面并安装 Web 依赖。Node.js 只在构建阶段使用。

```powershell
npm.cmd --prefix frontend ci --ignore-scripts
npm.cmd --prefix frontend run build
python -m pip install -e ".[web,web-test]"
python -m aiperf serve --workspace "D:\AI-PERF\runtime"
```

`--workspace` 使用绝对路径，可以复用已有的 CLI 工作区。将任务配置放入 `<workspace>/jobs/`，数据和附件保持相对于配置文件的路径。配置中的 `target.authorization_acknowledged` 必须为 `true`。在 `http://127.0.0.1:8000/` 选择配置，核对目标和执行参数，勾选授权后启动。端口占用时可添加 `--port 8765`。详见[任务配置示例](examples/local-execution/README.md)。

也可在「请求调试」粘贴浏览器的 **Copy as cURL (bash)** 或新建请求，编辑参数并确认目标后用当前草稿试发。单步骤 JSON 请求可在「批量用例」选择 UTF-8 CSV、JSON 对象数组或 JSONL 文件（最多 2 MiB、5,000 条），添加来源和目标路径并预览后保存。未选择数据文件时，保存会创建一条使用固定草稿的用例。效果任务可检查例如 `/data/status` 是否等于 `succeeded`。性能任务循环使用同一数据集，按请求数或时长停止。保存后点击「前往本机测试」选中新配置。多步骤任务可按示例准备任务 JSON。

内网运行需要 Windows 上的 Python 或 Conda、浏览器，以及配套的本地 wheel。FastAPI 同时提供页面和 API，SQLite 随 Python 使用，无需另外部署服务。安装命令和使用限制见[Windows 本机交付说明](docs/development/web-history-delivery.md)。

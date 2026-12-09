# Windows 本机执行与运行报告

## 范围与实现

Windows 首先覆盖效果采集和性能测试的执行。FastAPI 以单进程在 `127.0.0.1` 托管 Vue 和 API。页面与 CLI 共享任务配置、执行协调器及本地 Run 存储。Python 环境内的 SQLite 保存快照、用例尝试、步骤及统计，效果正文单独落盘。

```text
Vue → FastAPI 本机执行与报告 API
      ├─ cURL 草稿 → 单次 HTTP 试发
      ├─ 草稿 + 可选批量数据 → 绑定校验与预览 → jobs/ JSON + JSONL
      ├─ jobs/ JSON → 共享任务入口 → 效果/性能协调器 → 授权的目标 API
      └─ Run 历史   → 只读 SQLite  → 既有汇总逻辑
CLI ───────────────→ 共享任务入口
```

- `src/aiperf/application/local_job.py` 接入共享配置校验、数据和附件加载、传输和执行。CLI 保留既有命令，两种入口使用同一 Run 锁和快照验证。
- `src/aiperf/web/` 负责配置目录、任务预览、授权启动、停止、当前执行状态、历史列表及报告。请求启动时对比配置摘要，页面提交操作还须与服务同源。
- `frontend/` 提供执行及报告页面。Vue 构建结果由 Python wheel 收录，页面从本机服务加载全部运行资源。
- 内容采集与答案评估分开。效果报告展示用例覆盖、尝试次数、实际 HTTP 请求数和产物大小。性能报告展示事务数、吞吐、时延百分位和正式阶段及准备阶段的请求数。TTFT 当前不可测。

## 使用页面执行

1. 用 `python -m aiperf serve --workspace "D:\AI-PERF\runtime"` 启动，浏览器打开 `http://127.0.0.1:8000/`。工作区使用绝对路径。端口占用时可加 `--port 8765`。
2. 把 `aiperf-local/1` 任务 JSON 放在工作区的 `jobs/` 顶层。数据与附件路径按配置所在目录解析。只需放入实际任务 JSON，报告导出限制等辅助文件可放在其他目录。参考[可运行配置示例](../../examples/local-execution/README.md)。
3. 配置填写允许访问的目标 origin，并在授权后设置 `target.authorization_acknowledged: true`。凭据仍从启动服务的进程环境变量读取。页面点击「刷新配置」，选中配置，核对目标和并发并勾选授权后启动。服务端校验并发上限 100。
4. 效果采集逐条落盘，失败或中断的 Run 可用原配置尝试续跑。续跑保留已成功记录，并受原快照、用例和重试预算约束。性能配置按事务数或时长二选一，执行中不重试，重新执行时填写新的 `run_id`。
5. 可在页面请求停止。程序结束在途任务的清理后，已生成的 Run 可查看部分报告。初始化期间停止可能没有产生运行日志，可以刷新配置检查后重新启动。

页面一次执行一个任务，无队列。这个限制仅作用于当前 Web 服务进程。同一 Run ID 另有持久化 Run 锁，不同 ID 的 CLI 执行需按目标承载能力另行安排。页面当前执行状态随进程重启清空，Run 日志留在工作区。历史列表按 ID 排序，报告查询时聚合，大型 Run 可能耗时。历史中的 `running` 只表示日志尚未写入终态，也可能来自非正常退出的进程。效果报告的登记字节数来自日志，采集包导出会校验实际产物。

## 从请求调试创建任务

1. 在「请求调试」粘贴单条 **Copy as cURL (bash)**，或点击「新建空白请求」。检查方法、URL、查询参数、请求头和正文。重复的查询参数和请求头按编辑顺序保留，URL 查询参数填入独立的参数区。
2. 检查目标并勾选授权，按需填入临时凭据，点击「发送一次」。页面显示 HTTP 状态、耗时和去除已知凭据后的有界文本预览。临时凭据在发起试发时清空。
3. 需要批量执行时，在 JSON 草稿的「批量用例」中选择 UTF-8 CSV（首行为表头）、JSON 对象数组或每行一个对象的 JSONL。最多 2 MiB、5,000 条和 32 条映射。CSV 列值按文本读取，JSON 和 JSONL 保留原有类型。
4. 用 JSON Pointer 添加来源和目标，例如把 `/anchor_date` 绑定到 `/inputs/anchor_date`。同一来源可绑定多个目标。目标须已存在、类型兼容且互不重叠。点击「预览批量请求」校验全部用例，查看前 3 条绑定后的正文。单次试发始终使用原草稿，预览和保存均不会发送请求。
5. 选择「效果采集」或「性能测试」，点击「保存任务」。未选择数据文件时生成一条固定用例。效果任务可勾选「检查 JSON 响应中的业务状态」，例如要求 `/data/status` 等于 `succeeded`。字段缺失或不匹配时记录 `VALIDATION_FAILURE` 并保留采集响应。性能任务循环使用用例，支持并发和按请求数或时长停止。
6. 点击「前往本机测试」选中新配置，再次核对目标及参数后启动。有凭据引用的配置，运行前须在启动服务的环境设置页面列出的 `AIPERF_SECRET_<NAME>`。每次保存生成新的 Run ID。

`src/aiperf/web/request_lab.py` 复用 cURL 解析、HTTP 传输和任务验证，`request_batch.py` 复用数据集读取与工作流绑定。`src/aiperf/web/app.py` 注册同源 JSON 接口。`frontend/src/RequestLab.vue` 与 `RequestPairs.vue` 提供草稿和参数编辑，`App.vue` 与 `LocalExecution.vue` 负责页面切换与新配置选择。绑定附件和多步骤编排仍使用任务配置。Windows cmd/PowerShell cURL 方言待支持。

## 效果采集明细与导出

在「运行记录」选择已结束、失败或中断的效果 Run。在「采集明细」中翻页或展开用例，切换尝试和步骤，查看去凭据后的请求、响应、HTTP 状态、耗时和错误码。默认打开成功尝试，没有成功尝试时打开最近一次尝试。文本预览每份最多 8 KiB，并显示采集状态、大小和预览截断标记。预览会校验不超过 64 MiB 的单个产物。

「导出」包含当前 Run 的全部用例和所有尝试：

| 格式 | 文件内容 |
|---|---|
| Excel | 运行、用例、尝试和步骤工作表。步骤表包含文本预览、大小和状态，形似公式的文本按普通文本保存。 |
| JSON | `aiperf-effect-details/1`，保留用例、尝试和步骤的层次。按 UTF-8 文本或 Base64 保存完整的可用落盘内容，并标记不完整或不可用产物。 |
| ZIP | 复用 `aiperf-capture/1.3`，包含 Run 快照、采集记录、原始采集文件及校验清单。默认省略上传源附件。已记录采集文件缺失或损坏时，下载失败并提示。 |

Excel 和 JSON 合计每次导出最多读取 32 MiB 产物，单次导出最多 100,000 条用例、尝试和步骤记录，JSON 文件最多 64 MiB。ZIP 依据本机示例的采集包限额，最大 20,000 个条目、单条目 64 MiB、归档 520 MiB。同一页面服务一次生成或传输一份导出。更大的采集包可由 CLI 使用单独配置的限额生成。下载文件可能包含业务数据，按授权范围保存和分享。

## Windows 离线安装

开发机在干净的构建目录或全新的仓库检出中执行以下命令。Node.js 仅用于构建页面。

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
python -m pip install build
python -m build --wheel --outdir .\dist\windows-py311
python -m pip download --only-binary=:all: -r .\requirements\windows-py311-web.txt -d .\dist\windows-py311
```

以上依赖下载命令在联网的 Windows x64 / Python 3.11 上执行。将整个 `windows-py311` 目录复制到内网，在目标 Python 3.11 x64 环境中安装并启动。

```powershell
$wheels = 'D:\AI-PERF\windows-py311'
python -m pip install --no-index --find-links $wheels 'ai-perf[web]==0.1.0'
python -m aiperf serve --workspace 'D:\AI-PERF\runtime'
```

开发环境可用 `python -m pip install -e ".[web,web-test]"`。缺少静态资源时，根页面返回 `UI_NOT_BUILT`，健康和 API 仍可用。

## 验证与后续

```powershell
python -W error::ResourceWarning -m unittest discover -s tests/unit -q
ruff check --isolated --config 'lint.select=["E4","E7","E9","F"]' src tests
ruff format --isolated --check src/aiperf/cli.py src/aiperf/application/local_job.py src/aiperf/application/effect.py src/aiperf/application/performance.py src/aiperf/transport/aiohttp_transport.py src/aiperf/workflows/runner.py src/aiperf/persistence/run_store.py src/aiperf/web tests/unit/test_web_history.py tests/unit/test_web_execution.py tests/unit/test_web_effect_details.py tests/unit/test_web_request_lab.py tests/unit/test_performance_execution.py
```

- Windows x64 / Python 3.11.11 上通过 241 项单元及本机集成测试，覆盖历史及报告、效果执行和停止续跑、性能两种停止条件，以及授权、路径、配置变更和并发校验。
- 使用 `--no-index --no-cache-dir` 从本地 wheel 目录安装到仓库外的空环境。经安装后的 CLI 启动服务，在含中文和空格的工作区读取页面资源、运行两类任务、读取报告，并验证效果明细和三种导出。
- 独立应用内浏览器以本机合成数据验证效果采集、按次数完成性能测试、按时长开始并手动停止，以及相应的报告。用同一预览验证展开效果用例和下载 Excel、JSON、ZIP。
- 请求调试阶段在 Windows 验证从 cURL 导入和编辑到本机 HTTP 试发，再分别保存并执行效果和性能任务。浏览器验证效果 Run 的采集明细入口，并得到 3 个成功的性能事务。 HTTP、事务和性能采样窗口改用高精度单调时钟，本机复测得到非零 P95。`tests/unit/test_web_request_lab.py` 覆盖同源与授权校验、凭据遮盖、禁止自动重定向、互斥执行以及两种任务的保存和运行。
- 单用例请求调试版通过 246 项单元及本机集成测试。该版本的 wheel 在仓库外的干净环境中通过本地依赖离线安装，验证请求调试、效果/性能执行和三种效果导出。
- 批量绑定版通过 251 项单元及本机集成测试和 Vue 生产构建。集成测试覆盖批量映射、保存、效果运行、失败响应导出与性能数据循环。Edge 使用本机模拟接口验证从 cURL 导入、HTTP 200 试发、保存效果任务到报告显示 `VALIDATION_FAILURE` 和原响应。
- 本交付批次当时通过 CLI 创建失败子 Run；后续页面多步骤编排、SSE 指标和任务包下载已另行交付。Linux Worker 与结果包/导入按当前决定延期二期。批量绑定版的 Windows wheel 已在仓库外的干净 Python 环境中离线安装。由安装后的 CLI 启动服务，通过 API 验证 JSONL 预览、保存和执行，报告显示一条成功、一条 HTTP 200 业务失败。真实内网目标待验收。

## 工作流字段映射建议（2026-12-09）

工作流步骤的本地渲染预览现在同时返回字段映射候选。候选来源包括数据集样本字段和前序步骤声明的响应提取项；按 Unicode 规范化后的字段名、分隔符/大小写变化及名称片段进行确定性匹配，并检查类型兼容性。只保留唯一明显优胜项；名称歧义、样本类型不一致/缺失、敏感字段、敏感响应提取来源（如 `access_token` 路径、`Set-Cookie` 头）及文件 Multipart Part 不生成建议。

建议只包含来源指针、目标位置、匹配依据和类型说明，不回显样本值，也不会自动写入工作流。用户需显式采用；任务保存阶段仍由服务端验证完整数据集与绑定。匹配标签表示规则强弱，不是概率或语义理解保证；首版不推断同义词，无法匹配时继续手动配置。

本批在 Windows 本地运行完整测试 **320 项通过、1 项跳过**，修改文件 Ruff 检查/格式检查通过，Vue 生产构建通过。Microsoft Edge 可视验收未完成：当前计算机使用接口返回未批准访问 Edge；没有改用 Google 浏览器或真实内网地址。真实接口适配、Tokenizer/CV 资产验收仍按本文件及流式设计规格的未完成项处理。
## 当前状态核对（2026-12-09）

Windows 工作台后续已增加多 cURL 文档候选解析、可编辑多步骤工作流与托管附件、数据集目录/预览/编辑与可选 revision、字段映射建议，以及效果重试和失败/所选用例子 Run。页面也已接通 SSE/Tokenizer/CV Profile 配置与 Run 报告；相关逻辑由 `test_curl_import`、`test_web_request_lab`、`test_web_workflow_jobs`、`test_web_history` 等本地测试覆盖。效果重试设置标明尝试总次数含首发；子 Run 使用父 Run 快照，保留父记录并要求再次确认目标授权。

本地开发环境近期完整单测为 362 项通过、2 项因可选依赖未安装而跳过，Vue 生产构建通过；本次重跑的相关模块测试为 19 + 24 + 9 项通过。Microsoft Edge 本地页面访问在本次检查中被浏览器 origin 安全授权拒绝，因此未完成手工可视验收；不使用 Google Chrome，也不以自动化浏览器绕开授权。异步轮询/输出文件下载仍须依据经用户授权的真实接口契约适配；页面任务包下载现已交付；结果包/导入与 Linux Worker 按当前范围延期二期。干净 wheelhouse/venv 安装 smoke test 已完成；独立严格断网发行验收仍未完成。

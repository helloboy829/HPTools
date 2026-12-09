# 统一执行层与本地 CLI 交付

基线 `30ecc71`。用户结束 CC 协作后由 Codex 全部接手；仓库中没有 CC 遗留实现，本批补齐 workflows/application/run_store/CLI。原并行任务书保留为历史，顶部已注明新的所有权。

## 本批可用能力

1. **工作流**：严格定义校验、前序响应命名变量、JSON Pointer/唯一响应头提取、原生 JSON 类型与显式 json_string 转换、按索引保留重复 query/header/form/multipart、多附件顺序，以及 text/binary 整值绑定。目标位置必须在模板中存在，不自动创建中间容器。绑定/提取失败后跳过后续步骤，不串用其他用例的 ID，不修改模板/数据集。
2. **真实执行**：复用 aiohttp 单次传输；上传受管理附件、提取 ID、绑定业务调用。每 attempt 独立上下文，事务总超时与上游取消传播；不在工作流/传输层重试。
3. **效果**：逐步骤保存实际业务输入与完整原始输出的去凭据产物，保存失败输出、SHA-256、完整性与 attempt/step 关联。答案质量始终 NOT_EVALUATED，不把 HTTP 成功当答案正确。
4. **重试/恢复**：显式有界重试（含首发 1..100 次、固定/指数退避、最长间隔 86400 秒）、按可重试类别配置；从头重放须明确允许。SQLite 先记录 attempt/请求意图，提交产物后才提交成功；恢复核对不可变快照、附件和成功产物哈希，跳过成功项、不重置预算/等待时点。OS 文件锁限制每 Run 一个执行者，关闭或进程退出后系统释放。
5. **失败子 Run**：CLI 显式选择父 Run，验证用例/工作流/目标相符后只执行失败/未完成项；新预算、parent/root、父快照摘要及来源 attempt 保留，原记录不覆盖。
6. **性能**：并发 1..100；count/duration 严格二选一、数据循环、case/request/cycle 关联、失败占计划次数、不补成功数、到时停派发、有界收尾。只保存轻量事实，计数和基础事务吞吐不依赖正文采集，不做 expected/答案内容判断。HTTP 失败的完整响应仍消费到结束。
7. **测量范围**：默认 end_to_end；call_only 明确准备/业务分界、用户确认 ID 可复用、保守 TTL。逐用例准备结果只在内存隔离保存，准备次数/耗时单列。准备失败阻止正式派发，到期明确停止，不自动补传/刷新，不跨 Run 缓存 ID。
8. **入口**：`python -m aiperf run/resume/rerun-failed/inspect`，安装后也可用 `aiperf` 命令。本地 JSON 配置解析拒绝未知字段/重复键、限制配置大小/用例数，附件显式绑定且相对配置目录校验。凭据从本机环境按名字注入，可配置内部 CA，错误输出不回显异常原文。

运行步骤、完整配置、重试及性能改法见[本地执行示例](../../examples/local-execution/README.md)。示例使用 `.invalid` 与未确认授权标记，必须按真实已授权接口修改后才能发送。数据格式由已有 Reader 支持 CSV/JSON/JSONL；CLI 初版按 max_cases 限额将用例载入内存，附件/响应流式处理。

## 核心 API 和文件

```python
from aiperf.workflows import WorkflowSpec, WorkflowRunner, StepBinding, ResponseExtraction
from aiperf.application import EffectCoordinator, RetryPolicy
from aiperf.application.performance import PerformanceConfig, PerformanceCoordinator
from aiperf.persistence.run_store import RunStore
```

调用边界保持 `send_step(RequestStep) -> StepResponse`；WorkflowRunner 不导入 HTTP/Web/数据库。`HttpWorkflowAttempt` 负责传输与可选产物，协调器负责模式策略，RunStore 负责本地持久化。旧 FixedConcurrencyRunner 保留原 API，无须把运行模式强塞进旧配置。

主要新增文件为 `workflows/{models,binding,runner}.py`、`application/{serialization,http_workflow,policies,effect,performance}.py`、`persistence/run_store.py`、`cli.py`、`__main__.py`；新增四个测试文件及完整合成配置。已有 transport 增加安全配置事实、已知秘密字面量和请求开始观察点，供恢复校验/产物脱敏/请求计数使用；原单次 HTTP API 保持兼容。

## 持久化与计量边界

- 本地格式是 `aiperf-local/1`；效果/性能快照分别标记 `aiperf-local-effect/1`、`aiperf-local-performance/1`。这是直接执行配置和本地 SQLite，不是 1.0/1.1/1.2 ZIP 兼容实现，不接受任务 ZIP 后自动运行。
- `workspace/assets/` 存内容寻址附件；`workspace/runs/<run_id>/run.sqlite3` 存 metadata/attempts/steps；`responses/<UUID>.bin` 存输入/输出。产物身份/大小/哈希由记录关联，不根据文件名顺序配对。崩溃后未提交的孤立文件不能当成功；自动清理尚未实现。
- 已提交成功记录及产物在恢复前校验；损坏时停止并报告 CHECKPOINT_INVALID，不因本地文件丢失自动重新调用模型。snapshot/数据/目标/超时/重试策略变化则拒绝同 Run 恢复；新配置应创建新 Run。
- 中断 attempt 保留为 interrupted，不假定外部未生效；只有显式允许从头重放且仍有预算才继续。当前不从失败步骤恢复，也不跨 attempt 复用上传 ID，不承诺远端恰好执行一次。手动失败重跑命令本身是用户显式发起的新执行。
- 重试类别初版支持连接错误/超时/重置、事务超时、DNS、HTTP_429 和明确 HTTP_5xx；拒绝将认证/映射/本地写盘等稳定配置错误配置为重试。尚未读取 Retry-After 或支持任意业务错误码。
- 产物屏蔽已知凭据的字面量和 JSON 转义形式；快照拒绝明文认证字段/已注入秘密。不是任意隐私识别器，URL 编码/外部新凭据及业务敏感信息仍需独立导出策略。
- 性能的 HTTP 次数在通过本地构建/附件校验后、进入 HTTP 客户端尝试时计数；取消可能发生于连接池/建连/上传阶段，因此不等于服务端必然收到的次数。逻辑事务、步骤尝试与准备请求分开。
- duration 从正式调度开始计时，准备阶段排除；到点停止**新事务派发**，既有串行事务可在收尾期限内继续后续步骤。call_only 的 TTL 在准备响应提取结束后起算，每个正式步骤发送前检查；这是调用方配置的保守窗口，不代表已向目标服务验证有效期。
- `transactions_per_second = 正常完成事务数 / 正式开始到收尾结束的秒数`，完成数含 HTTP/协议失败，取消单列；正文按解压后字节计数。事务耗时包含工作流绑定/提取，正式窗口含调度与 SQLite 记录开销。尚未校准负载生成端瓶颈，不能据此承诺极高吞吐准确性。
- SSE/流式 Profile 可按步骤配置内容/usage Pointer 与模型标识，并随任务和 Run 快照保存；性能执行器通过 `HttpWorkflowAttempt` 消费并持久化轻量 generation facts。报告聚合 TTFT、生成窗 Token/s、Token 来源/估算范围和覆盖率；无 Profile、无终止事件或无可信 Token 时展示不可测/估算状态，不以首字节或完整响应耗时冒充 TTFT，也不将块级间隔称作实测 ITL。真实内网协议字段、常见模型 tokenizer 离线资产和 CV 视觉预处理配置尚未验收，仍需按目标接口和受信任资源适配。
- inspect 在运行目录无其它执行者时读取轻量事实，不输出正文；本批摘要由 CLI 输出，尚未提供历史聚合报告服务。失败子 Run 的初版从匹配源用例集选取失败项；跨父/子 Run 合并、子 Run 再次分叉与多级筛选体验仍需扩展。

## 验证证据

Windows / Python 3.11.11 / aiohttp 3.13.5：202 项测试通过（上一版 167 项，本批新增 35 项），ResourceWarning 作为错误；全仓 src/tests Ruff 静态检查通过，本批 19 个 Python 文件格式检查通过。

已在本地使用 `pip wheel . --no-deps --no-build-isolation --wheel-dir dist` 构建 wheel，验证新增模块及 `aiperf = aiperf.cli:main` 入口元数据。生成物在被忽略的 dist 目录；这不代表包含依赖、Vue 或完整离线发行包。

```powershell
$env:PYTHONPATH = 'src'
& '.\.venv\Scripts\python.exe' -W error::ResourceWarning -m unittest discover -s tests/unit -q
& 'D:\software\conda\envs\llamafactory\python.exe' -m ruff check src tests
```

新增覆盖：并发乱序不串 ID、重复执行不修改模板、Pointer 转义/类型/空值/重复响应头、工作流超时/取消、真实上传/请求/产物、已知秘密脱敏、单执行者、快照和产物篡改拒绝、成功项不重放、预算耗尽不重置、等待重试时取消/恢复、采集超限不发网络、失败子 Run/CLI 往返、count 循环/失败不补数、duration 收尾取消、call_only 准备失败与过期、不评 expected。测试只访问 127.0.0.1 随机端口。

本批为 Windows 实测；Linux 源码分支未运行验证，OS 锁的 POSIX 分支及进程强制退出/断电演练仍需在目标平台执行。原依赖版本未变，不新增服务端/前端运行依赖。

## 后续开发顺序与未交付内容

Windows 工作台、数据集可选历史版本、多 cURL 工作流、效果重试/选中用例子 Run、SSE/AI 指标及离线 Tokenizer Profile 管理已按各自交付记录实现。仍待完成：结果 ZIP/导入服务与 Linux Worker（按用户决定列入二期）、严格断网的独立干净 Windows 发行验收、浏览器 GUI 全流程验收，以及需要真实接口契约的异步轮询/输出文件下载/动态认证适配。真实模型 Tokenizer 资源、许可和计数准确度需由用户提供或批准具体离线资产后再验收；CV 专用视觉预处理与视觉 Token 尚未实现。Run 总磁盘配额、跨 Run 历史合并等扩展也仍待单独排期。

## 工作区 Tokenizer Profile 与性能 Run 接线（2026-12-09）

Windows “模型资源”页可登记本地 `tokenizer.json`、规范化模型别名、revision 和明确的可见输出文本计数口径。资源通过既有 AssetStore 内容寻址保存；注册表原子写入，限制大小/数量、拒绝重复键、别名冲突、路径字段和无效 JSON。删除 Profile 不会删除共享 Asset。

性能任务加载时只为 SSE Profile 声明的 `model_id` 选择别名命中的资源，并在首个网络请求前核验文件大小/SHA-256；若可选 `tokenizers` native library 可用，同时解析 Tokenizer JSON。没有匹配 Profile 时使用版本化的 `unicode_script_heuristic_v1` 估算；可选库缺失时对已匹配 Profile 仍带 Profile/资源来源信息地降级为估算；服务端可信 usage 优先于本地 tokenizer。运行期间 tokenizer 实例与已验证资源路径缓存，避免每个请求重复读取/哈希。Run 快照记录命中的 Profile 别名/版本/哈希/大小、SSE Profile 和通用估算器版本；业务正文不进入通用快照。

本地文本 tokenizer extra 独立于 Windows Web 基础依赖；受控外网构建可用 `pip install .[web,model-tokenizers]`，对应 Windows/Python 3.11 依赖版本见专用 requirements 文件。安装/构建本身已验证；未制作哈希化 wheelhouse，也未完成许可证/供应链审批或 Linux 依赖验证。应用不自动调用 Hub、不运行 remote code、不下载 tokenizer。离线包须由用户/运维提供已审查资源。仅统计 SSE 产生的可见输出文本；不加特殊 Token、不还原 chat template、不估输入 Prompt。CV/VLM 图片和视频仍按明确图像/帧事实统计，绝不套用此文本 tokenizer。

验证：Windows 原项目开发环境全套 **360 项通过，2 项可选依赖相关跳过**；另建 Python 3.11 隔离环境，按 Web+Tokenizer 锁安装真实 `tokenizers==0.23.3` 和 Web/API 测试依赖后，全套 **360 项通过、0 跳过**，包括合成 WordLevel tokenizer 实测及 SSE→Run 报告端到端。Vue 生产构建通过。全仓 E4/E7/E9/F 检查通过；改动文件 Ruff 检查和格式检查通过（测试文件沿用了原有 `SIM117` 基线忽略）。未完成 Edge 可视验收、真实 Qwen/DS/GLM 资源/许可/准确率验收及 Linux/离线 wheelhouse 验收。

## CV 图像/帧执行与历史报告（2026-12-09）

工作流 performance step 可将图片数或帧数（至少一个）、总像素数 **或** 单图/单帧宽高、可选输入字节映射到 `/values/...` 的 Dataset JSON Pointer。每个用例在开始目标请求前验证全部指针都存在且为非敏感的显式整数；计数/像素/字节为非负，尺寸为正。宽高按单图/单帧尺寸解释并乘对应显式数量；同一请求图片和帧同时非零、或其图片尺寸不一致时，必须在 Dataset 显式提供总像素。CV Profile 仅 performance 可用，call_only 中不能挂在准备步骤。

已尝试的 CV step 持久化显式工作量、HTTP response body 收取字节（aiohttp 自动解压后的 body 流口径）、响应完整性和 step 耗时；失败前未发送/跳过/未记录的 CV step 不加入图片/帧工作量总量，会单列 coverage、未尝试、跳过及未记录数。请求图片/s、帧/s 是本工具尝试发送的显式输入工作量率，不声称服务端处理成功吞吐；步骤平均耗时与工作量匹配的摊销耗时分列。视觉 Token 明确不可测，文本 SSE Token 指标独立保存。

本批本地合成测试覆盖全数据集 preflight 无部分流量、HTTP hard-limit 部分响应、count 循环、SSE/CV 不混数、call_only 边界、取消后历史重建和 history API 投影。Windows 完整测试 **362 项通过、2 项可选依赖跳过**；隔离 Python 3.11 环境 **362 项通过**；Vue build、全仓 E4/E7/E9/F 和改动文件 Ruff 检查通过。未做 Edge 可视手工验收、真实 CV/VLM endpoint 验收、图像自动解析或预处理器/视觉 Token 验收。


## Executable task package 1.2 preflight (2026-12-09)

Added JSON Schema Draft 2020-12 documents for the task manifest and payload, composing the mode/retry/recovery policy from `schemas/1.2/run-policy.schema.json`. The payload carries workflow/dataset references, hashed attachment and tokenizer assets, credential names without values, streaming/CV profiles, transport limits, and optional child-Run lineage. A child task must freeze its parent snapshot digest and selected case IDs; validation requires exact set equality between selected IDs and packaged Dataset case IDs to prevent a worker that traverses the whole dataset from executing unselected cases. Bounded effect retry records full-workflow replay permission; performance cannot retry or evaluate content. `call_only` requires explicit reusable-ID permission, start step and TTL.

`aiperf validate-task --package <absolute-zip> --limits <absolute-json>` now validates task ZIP files without extraction or network access. It enforces configured archive/file/expanded/compression limits, member type/path uniqueness, manifest/member/checksum agreement, snapshot digest, JSONL row structure and uniqueness, asset references, workflow and target authorization, credential redaction, execution mode and profile semantics. Result output is limited to safe identifiers, hashes, counts and capability names. The CLI requires caller-supplied `PackageLimits`; no product limit defaults are invented.

This milestone now includes **Windows CLI task export plus preflight validation**. `aiperf export-task --config <absolute-json> --workspace <absolute-dir> --output <absolute-zip> --limits <absolute-json> --minimum-worker-version <version>` prepares local inputs without reading credential values or creating an executable Transport, includes referenced content-addressed attachments/Tokenizer/CA assets, records child selection lineage, validates the temporary 1.2 ZIP and atomically publishes without overwriting an existing destination. Tests use generated local data and do not send network requests.

At the original CLI-export milestone, Web download integration had not yet been delivered; it was completed in the subsequent Windows page task-package download batch below. This does not deliver Worker-side secret injection or execution, a Linux Docker image, result package/import/idempotency, or Windows/Linux round-trip. Linux Worker is scheduled for phase two. Hashes do not authenticate a sender. Microsoft Edge visual acceptance remained pending after the CLI batch and is still open as recorded below.


## Windows 页面任务包下载（2026-12-09）

“本机测试”页现在可对当前所选的已校验配置下载 1.2 可执行任务 ZIP，即使该 Run ID 已执行、不能再次启动也可导出。页面先展示授权目标，并要求用户勾选授权；同源 API 同时要求严格布尔确认和预览摘要。若配置变更则拒绝导出并要求刷新。导出复用已经读入的配置对象，避免校验摘要与导出配置之间的重读竞态；导出本身不创建 Transport、不解析密钥值、不发目标请求，也不改变 Run 状态。ZIP 包含必要数据与附件。

页面导出复用效果 ZIP 的单并发下载槽与临时目录生命周期，设置固定包大小限制；完成或异常都会清理临时文件并释放槽，客户端取消时等待后台打包结束后再清理。Worker 最低版本元数据当前写入 `0.1.0`，仅为协议字段占位，不代表 Linux Worker 已交付或兼容性已验收。

Windows 本批验证：全套单元测试 419 项通过、2 项跳过（`runtime/web-dev`，Python 3.11）；本机测试页面 API 测试覆盖 ZIP 回验、过期摘要、严格授权、同源拒绝与不触发网络/Run。`npm ci --ignore-scripts` 按锁文件安装后 `npm run build` 通过，未报告依赖漏洞；改动 Python 文件 Ruff 检查/格式检查和 `git diff --check` 通过。未做真实浏览器点击验收。Linux Worker、结果包/导入、跨端执行与二期事项继续延期。


## 一期收尾验收复核（2026-12-09）

任务包 Tokenizer 样例回归已定位为测试夹具错误，不是生产导出器回归：可选 `tokenizers` 引擎在 `model.type=BPE` 缺少 vocab/merges 时拒绝解析。测试现改用结构完整的 WordLevel tokenizer JSON；无可选引擎时 fixture 也输出同一有效 JSON，BPE 缺项样例仅用于负向校验。修复后：装有 `tokenizers` 的 `llamafactory` 环境完整单测 419 项通过、26 项因其它可选依赖/条件跳过；基础 `runtime/web-dev`（无 `tokenizers`）完整单测 419 项通过、2 项跳过。两种环境的目标导出回归测试均通过。

一期离线发行检查已在当前 Windows 主机完成受控验证：前端生产构建成功；在临时干净源码副本构建 wheel，确认仅含当前 index 引用的 JS/CSS 两个静态资源；使用 `--no-index` 从本机 Windows wheelhouse 将该 wheel 安装到新 venv，再从仓库外启动已安装 CLI，首页、JS、CSS 与 health API 均返回 200/ok。wheel SHA-256：`d5cf892e37798ac569ec262f2eda7a6f879a1d3484a4dc5842ef39075807b8f8`。此验证证明该 wheelhouse/venv 路径可用，不等同于独立干净机器、严格物理断网、哈希化供应链/SBOM/许可证审核或升级回滚验收。

本轮拟进行的 Edge 本机 GUI 页面验收被浏览器 origin 安全授权门拒绝；用户虽已授权使用浏览器，工具仍返回拒绝访问。遵守门禁，未尝试换 Chrome、CDP 或其他自动化绕过。页面功能的证据限于构建、API 集成和本地 CLI 安装烟测，真实 GUI 旅程仍开放。


## Windows 源码试用说明（2026-12-09）

新增 [Windows 快速开始](../WINDOWS_QUICKSTART.md)，明确从 GitHub clone/pull、Python 3.11 x64 与 Web extras、Node.js 仅用于构建 UI、Vue 构建、独立 workspace、loopback 启动、health check、首轮安全条件和排错。该说明面向源码试用，不表示仓库已发布安装程序或离线 wheelhouse。本轮再次在带 tokenizer 的环境验证 419 项通过、26 项因其它可选依赖/条件跳过；基础 Web 环境 419 项通过、2 项跳过。`npm ci --ignore-scripts`、Vite 生产构建、E4/E7/E9/F 和文档/差异空白检查通过。

本轮清理了本任务生成的 acceptance workspace/wheel/venv、临时源码副本、根目录 `build/`/`dist/`、Vue 构建目录 `src/aiperf/web/dist/`、`frontend/node_modules/`，以及 runtime 中可识别的历史 wheel/preview/workspace/验证脚本和构建日志。保留可复用的 `runtime/web-dev` 与 `runtime/windows-py311-wheelhouse`。两个旧的 effect-details preview 日志被 Windows 文件锁占用，未强制删除。虽然用户随后明确授权使用 Edge/Chrome，本地 origin 仍被浏览器安全 gate 拒绝；工具要求不得改用另一浏览器或自动化绕过同一拒绝，因此未继续 GUI 操作。页面 GUI 全旅程仍由另一台机器/人工验收。

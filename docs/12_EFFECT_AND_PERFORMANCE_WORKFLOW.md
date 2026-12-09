# 12 离线效果采集与性能测试工作流

## 1. 需求来源、决策与实现状态

2026-12-05，用户明确：AI-PERF 主要通过接口测试内网 AI 组件；Windows 提供便于操作的页面，Linux 独立执行；主体使用 Python/Conda，安装和运行必须离线。效果测试批量采集输入与输出，带出后评估；性能测试复用相同数据，支持按请求数和按持续时间执行。

本次只读核对了用户指定的 `花钱问效验证.txt`，其中有两组 Dify chat/workflow cURL 与对应 JSON 返回。原文含真实认证信息，不复制到仓库，不将原文当作可提交夹具，也不调用其中的地址。该文件是请求样例，不是权威组件清单或批量数据集。

| 项目 | 当前需求结论 | 当前代码状态 |
|---|---|---|
| Windows 离线页面 | 采用 Vue3 构建产物，由 Python/FastAPI 托管 | 已提供请求调试/工作流编辑、数据集导入/预览/编辑及可选 revision、本机任务执行/续跑/报告和任务包 1.2 页面下载。源码启动步骤见 [Windows 快速开始](WINDOWS_QUICKSTART.md)；独立严格断网发行与 GUI 全旅程验收仍未完成 |
| 效果测试 | 每条用例采集可关联的输入、原始业务输出和执行事实，支持完整导出 | 本地工作流/输入输出/attempt/续跑与采集 ZIP 1.3 已接通；支持独立校验及 Run 采集字节配额 |
| 性能测试 | 固定并发下支持请求数或持续时间二选一停止，循环同一数据集快照 | 本地执行器支持 count/duration 循环、完整链路/仅业务调用；Windows 页面提供数据集目录、编辑及可选 revision。更完整来源元数据、生命周期/保留策略仍有缺口 |
| AI 指标 | 通用 HTTP 指标必需，TTFT/token 指标按接口能力提供 | 已实现可配置 SSE Profile、TTFT、Token 来源/本地估算与吞吐报告；没有可信来源时标不可测/估算。真实接口字段、模型 tokenizer 资源和许可证仍须逐环境验证 |
| 跨端执行 | Windows/Linux 共享核心，离线 ZIP 双向交换 | 已有 1.2 task Schema/只读校验及 Windows CLI/页面导出；Linux Worker、结果包/导入未交付，按二期推进；效果采集包独立且不提供跨端执行 |

本文件与 01–09 的同步修订取代旧的“首期唯一固定请求数”和“所有 Run 默认不保存正文”约束。已经确认的是用户流程；具体字段命名、时间窗与收尾策略为下文的**建议实现基线**，不是对现有功能的描述。旧实施计划只记录当时已完成的代码范围。

## 2. 离线页面为什么可以使用 Vue

```text
外网构建机：Vue/TypeScript + Node.js → 构建 HTML/JS/CSS/字体/图标
                                        ↓ 随离线发行包带入
内网 Windows：Python/Conda → FastAPI → 本机浏览器访问静态页面与本机 API
内网 Linux：离线导入 Docker 镜像 → Worker CLI → 同一 Python 核心
```

Vue 是浏览器执行的 JavaScript。Node.js/npm 只在开发构建阶段使用；内网不执行 npm、不访问 CDN、不下载字体/图标/脚本、不调用外部分析服务，也不要求公网登录。Python 依赖需提供匹配平台和 Python 版本的离线 wheel/Conda 环境。页面访问本机 HTTP 服务，不依靠双击 `index.html`。

离线不妨碍访问已授权的内网 API。Linux 是否已有 Docker、Windows 浏览器版本、内部 CA 与 Python 精确版本仍要核实；若 Linux 不能使用 Docker，应另行决定 Python CLI 交付方式，不能假称 Docker 已可用。当前保留既有 Docker Worker 架构。

## 3. 从一条 cURL 生成批量请求

### 3.1 导入与显式参数化

1. 粘贴一条 cURL，静态解析 method、URL、header、query 与 body，不执行命令。
2. 页面展示草稿、秘密引用和不支持的选项。反斜杠续行与 `--location` 是样例兼容要求；导入重定向意图不代表自动授权跟随。
3. 用户选择哪些请求字段由数据集提供，形成 `RequestBinding`：源为用例 JSON Pointer，目标为 body/query/header/part 的明确位置。
4. 预览第一条实际业务输入，核对类型、目标和文件，再创建 Run。

不能从一条 cURL 猜出另外 99 条业务数据。自动化的是解析、按已确认映射替换和循环发送；用例数据仍由用户准备或在页面录入。

同一输入可以显式绑定多个目标。例如样例的 `/query` 与 `/inputs/userinput.query` 都取 `/values/question`；`userinput.query` 是含点的字面 JSON 属性，不能错误解释为两层对象。整值替换保留 JSON 原生类型，字符串插值只产生字符串；缺字段、类型不符或目标冲突均报错，不自动填空。

workflow 样例中的 `weather`、`holidays` 是 JSON 字符串，`prediction_json` 也是字符串形式的 JSON。必须保留这一层字符串；只有显式配置 `json_string` 编码/解码转换时才处理第二层 JSON，不因内容长得像 JSON 就自动反序列化。

包含编号、多个 cURL 和响应 JSON 的整份说明文件不能直接交给单命令解析器。文件导入界面需先识别候选命令、逐条展示并让用户选择；响应样例只是参考，不自动成为 expected 或执行步骤。当前尚无这种文件级导入界面。

### 3.2 推荐目录与数据格式

首版建议优先 JSONL；现有 CSV/JSON Reader 继续保留。一个场景一份配置和数据文件，避免不同接口的数据混用。

```text
my-project/
  chat/
    request.curl
    cases.jsonl
    assets/
  forecast/
    request.curl
    cases.jsonl
```

`cases.jsonl` 每个物理行是一条对象，`case_id` 唯一且稳定：

```jsonl
{"case_id":"chat-001","values":{"question":"示例问题一"},"expected":null}
{"case_id":"chat-002","values":{"question":"示例问题二"},"expected":null}
```

100 条数据就是 100 个对象。`expected` 不强制填写，便于先采集后在外网评估；缺少 expected 时效果结论为 `NOT_EVALUATED`，不能把 HTTP 成功当作答案正确。

附件在 `input_paths` 或受支持的 `asset_refs[*].path` 中声明，如 `assets/input.pdf`。相对路径以显式选择的场景数据集根目录解析，与进程工作目录无关；导入后转换为受管理 Asset 引用。路径只验证不自动执行，目录里的每一个文件也不会自动成为用例。目录和 ZIP 导入均要防穿越、超限和符号链接越界。

Windows 页面必须支持上传 JSONL/JSON/CSV、数据与附件 ZIP、预览/显式映射，以及模板下载。还可提供“导入本机目录”，由 Python 后端验证用户明确选择的根目录；浏览器不会凭文件中的绝对路径任意读取磁盘。目录选择的具体控件可后定，ZIP 导入必须有跨浏览器可用路径。

可参考仓库内的[脱敏示例](../examples/offline-ai-components/README.md)。它们是输入格式示例；可直接由 CLI 读取的配置和运行命令见[本地执行示例](../examples/local-execution/README.md)。

### 3.3 不同命令与跨接口变量

用户进一步明确：实际 cURL 不止已有样例，部分场景先上传文件获取 ID，再把 ID 传入第二个接口。通用结构解析、可审核映射推荐与两步流程属于产品范围。上传响应提取、每事务隔离、失败策略与端到端/仅业务调用性能口径见 [13 工作流规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)。本地配置已支持显式提取/绑定/执行；Windows 页面已支持多 cURL 文档候选、可编辑多步骤工作流及可审核字段映射建议。推荐不自动写入配置，解析支持范围仍以诊断结果为准，不代表覆盖所有 cURL 方言。

## 4. 效果测试：完整采集，再带出评估

默认顺序遍历所选 DatasetVersion 一次，不把重试当数据循环。100 条用例仍对应 100 个逻辑结果；效果关注结果，支持可配置有界重试、断点续跑与失败项重跑，所有 attempt/产物追加保留，已成功项不重复。并发可配置，建议默认 1。次数/间隔由本地配置明确提供；本地 CLI 与 Windows 页面已支持这些执行能力，DatasetVersion 元数据管理仍待实现。详细规则见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)。

每个 Run 固定请求配置版本、数据集版本/顺序、Asset 哈希、绑定规则、执行参数和代码版本。每条记录至少含：

- `run_id`、`case_id`、`request_index`、`attempt_index`、step 与来源信息；
- 实际业务输入，包括替换后的业务 body、query 和附件引用，凭据位置为引用或脱敏值；
- HTTP 状态、传输/协议/业务执行状态、开始时间、完整耗时和失败原因；
- 原始业务响应产物引用、可选提取答案、截断/缺失标志；流式接口同时保存有序事件及最终业务输出；
- 可选 expected、评估状态、使用的规则版本；采集完成与效果评估通过是不同状态。

导出为版本化**效果采集包**，至少含 `manifest.json`、Run 快照、脱敏 `dataset.jsonl`、`records.jsonl`、输入/输出产物目录与哈希清单。按引用包含评估必需附件；只导出当前 Run，不能夹带全部工作目录。

业务正文保留用于外网评估；认证头、Cookie、密钥及响应中回显的已知凭据仍须去除。日志、WebSocket 和通用统计报告不载完整正文。正文流式落盘，逐条结果追加写入；配置单条/总量/磁盘/保留限制。超限时明确记录不完整并提示，不能静默截断后宣称“全部输入输出已导出”。具体容量不在本次虚构。

Windows 本机效果报告提供用例分页、尝试切换、按步骤预览输入输出，以及 Excel、JSON 和 ZIP 下载。Excel 保存文本预览，JSON 包含完整可用的落盘正文，ZIP 携带原始采集产物、快照和校验清单。

“导出采集包”是本地文件功能，不自动上传外网、不附带云评估依赖。用户按自身数据管理流程带出，再用自己的脚本/评估工具处理。无需首版内置 LLM-as-a-judge。

## 5. 性能测试：复用数据与两种停止条件

`test_kind=performance` 与效果 Run 引用同一 DatasetVersion 和请求场景；各次网络执行独立，不能把效果返回当作性能结果。所有已调度逻辑事务（包括构建/传输失败）均计入请求数，不以“成功 300 次”为停止条件；单个事务中的网络步骤另计。

性能正式阶段只关注真实请求执行与指标，不做答案内容/expected/语义检查，所有层强制单次尝试。数据循环是新的计划事务，不能用于隐式补失败；中断后不自动续压。多步默认完整链路，用户可切换仅业务调用并明确准备阶段，见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)。

### 5.1 按请求量

建议配置为固定并发 + `stop_condition={"kind":"request_count","request_count":300}`。100 条数据按稳定 ordinal 循环三次；第 i 个请求使用 `(i-1) % 100` 对应样本。记录 `case_id`、`request_index`、`cycle_index`，不能把 300 次称为 300 个不同用例。

### 5.2 按时间

建议配置为固定并发 + `stop_condition={"kind":"duration","duration_seconds":600}`。有空位且仍在派发时间窗内就取下一条数据，读完循环。持续时间与请求数互斥，不猜测两个值谁优先。

建议以首个正式派发的单调时钟为 t0，在 `[t0,t0+600)` 派发；每次派发前检查截止点。到点后停止新派发，在途请求按请求时限和显式收尾宽限结束。记录 `dispatch_duration_seconds`、`drain_duration_seconds`、总墙钟时间和 `stop_reason`；达到持续时间是正常完成，不是用户取消。收尾超限的请求标为取消/不完整，不能按正常响应计算。

因此“跑 10 分钟”默认指派发 10 分钟，程序收尾可能更晚。若业务要求总墙钟严格 10 分钟，应另设硬截止策略，并接受被截断的在途请求；不把两种策略混为同一指标口径。

### 5.3 复用数据的注意事项

固定并发是闭环负载，不保证固定 RPS。缓存、重复业务 ID、去重、会话状态和限流都会影响结果；报告必须展示数据集大小、重复次数/覆盖率和相关配置。不能未经用户选择就更改输入、增加随机业务 ID、清空缓存或重复使用同一个会话。

独立用例默认不承接前一个返回的 `conversation_id`；多轮场景必须显式定义会话归属和步骤。性能测试支持 blocking 与 streaming，但二者分别记录模式并比较，不自动把 blocking 改成 streaming。

## 6. 指标的适用条件

| 指标 | 采集/计算条件 | 缺少能力时 |
|---|---|---|
| 完整请求/事务耗时、p50/p90/p95/p99 | 单调时钟，读到协议正常结束，注明成功/失败样本范围 | 无有效样本为 null |
| 请求吞吐量、成功吞吐量 | 完成数/成功数 ÷ 明确统计窗口；含收尾的全 Run 口径与窗口内口径分开 | 不混用分子分母 |
| HTTP、协议/必要步骤执行情况 | 性能记录传输/HTTP/协议完整性和必要变量，不评答案内容；效果采集与外网评估分离 | 不生成伪效果正确率 |
| TTFB | 请求开始至首个响应体字节；响应头到达时间单独记录 | 不冒称 TTFT |
| TTFT | 流式协议中首个非空生成内容事件到达；排除心跳、角色、开始事件 | blocking 接口通常 NOT_AVAILABLE |
| 生成内容事件间隔 | 可解析流式内容事件与单调到达时间 | 不将 TCP chunk 间隔当 token 延迟 |
| ITL/TPOT | 需可靠 token 计数与事件归属；聚合分块只能给有说明的估计 | 标注估算或 NOT_AVAILABLE |
| 输入/输出 token 数、token 吞吐量 | 可信 API usage 或离线本地 tokenizer；记录来源、版本、范围与算法 | 不拿字符数或业务工作流总 token 数冒充最终输出 token |

通用指标适用于所有组件；TTFT/ITL/token 吞吐量只在协议提供对应证据时展示。组件可能返回预测结构、文件、工作流结果而非生成 token，页面用“不可测 + 原因”表达，不强行填 0。

本次样例均为 blocking，且 usage/token 字段为 0。非空输出下这些值不能直接视为可信输出 token 数。完整响应耗时不能当 TTFT，workflow 的 `elapsed_time` 只是服务端事实，不能替代客户端端到端耗时。

建议提供本地 tokenizer 适配选项，但不作为普通组件测试的强制重型依赖；模型文件、词表和包必须离线提供，禁止运行时访问 Hugging Face 下载。计数来源为 `server_usage`、`local_tokenizer` 或 `unavailable`；估计值标注估计方法。

建议指标公式：TTFT 为首生成内容到达减发送开始；TPOT 在可信最终输出 token 数 N>1 时，以“末生成内容到达减首生成内容到达”除以 N-1，分块粒度不能逐 token 对齐时标为估计。逐 token ITL 只有逐 token 时间可观测时才给出，否则展示内容事件间隔。单请求端到端输出 token 速率为 N/完整请求耗时；生成阶段速率为 (N-1)/生成时间，两者单独命名。系统输出 token 吞吐为统计窗口中具有可信计数的成功输出 token 总量除以同一完整窗口，同时报告计数覆盖率；部分可计数不能冒称覆盖所有请求。

性能正式模式只保存轻量逐请求事实和统计，避免答案评估或正文写盘影响测量；内容调试由独立单用例试跑/效果 Run 承担。响应缓存上限不等于响应读取终点：仍须消费到协议结束并提取指标/步骤必需事实，或明确标为超限失败，不能把读到上限的短耗时当完整成功耗时。

## 7. 模块边界与数据模型建议

`RequestImporter → RequestSpec + ImportDiagnostics → RequestBinding + DatasetVersion → RenderedRequest → Transport/ProtocolAdapter → ResponseFacts → CaptureSink / Metrics → ExportService`。

- `RequestImporter` 只解析草稿与重定向意图；不联网、不打开 cURL 声明的本机文件。
- `RequestBinding` 明确源/目标 Pointer 与转换，不能和 Reader 的源文件字段映射混为一层。
- `WorkloadConfig` 描述 test_kind、停止条件和数据选择；旧 ExecutionConfig 暂不等价于新配置。
- `Scheduler` 控制并发、停止和取消；`Transport` 负责 HTTP、超时与资源；协议适配器解析 Dify/其他 SSE。
- `CaptureSink` 流式保存脱敏业务输入输出；`Metrics` 消费时间事实和可信计数；Engine 不依赖 FastAPI。
- `ExportService` 产生与离线执行结果包用途不同的采集包；不能用 CSV 表格代替所有原始产物。

关系建议：`Task → TaskSnapshot → Run → RequestRecord → Input/OutputArtifact`；Run 同时绑定 `DatasetVersion`、Request/Binding/Profile 版本。一个 DatasetVersion 可被多个效果/性能 Run 引用。SQLite 仅存索引与元数据，大正文和逐请求明细由文件产物承载。

## 8. 分期与验收

1. **输入入口**：完善样例 cURL 兼容；显式绑定、数据模板、完整导入校验与数据集版本。验证相同 question 替换两个字段、带点的 key、字符串 JSON 不变。
2. **效果闭环**：真实 HTTP/文件链路、逐条落盘、失败保留、输入输出采集包。100 条用例得到 100 条关联记录，导出可在独立脚本中读取，无凭据。
3. **性能闭环**：count/duration、循环、指标和 streaming。100 条数据 count=300 恰好三轮；duration 到点不再派发且有收尾记录；blocking 的 TTFT 为不可测；SSE 心跳不触发 TTFT。
4. **Windows 页面**：导入、预览/绑定、效果采集、从同一数据集创建性能 Run、按次数/时长切换、结果下载；干净离线机器无 Node/CDN 可用。
5. **Linux 与交付**：新协议草案、能力拒绝、独立 Worker、离线镜像、采集/性能结果包回传、断电/中断恢复验证。

本地 CLI 已串联工作流/数据集/真实 HTTP、效果输入输出/有界重试/检查点续跑/失败子 Run，以及性能 count/duration 和两种测量范围。效果采集 ZIP 1.3、独立校验、性能百分位及 Run 采集字节配额已实现，见[采集与报告交付](development/capture-report-delivery.md)。当前还有页面配置编辑、SSE/AI 指标、结果包/导入等缺口；Windows `export-task` 可生成并回验 1.2 任务包，但 Linux Worker 与跨端执行验收列入二期。可运行示例见[本地执行](../examples/local-execution/README.md)，边界见[统一执行层交付](development/unified-execution-delivery.md)。

## 9. 仍待核实

- 内网 Windows 浏览器/Python 版本、Linux Docker 可用性、CPU 架构和内部 CA。
- 每种组件的业务成功条件、输出提取路径、是否提供 streaming 和可信 token 用量。
- 实际数据/文件/响应规模、磁盘容量、保留周期、允许带出的业务字段及附件范围。
- 固定 RPS、阶梯负载与预热是否后续增加；效果重试的具体次数/间隔。效果重试/恢复、性能禁重试、默认完整链路/用户可调与持续时间均已确定。

## 10. 外部参考与使用边界

2026-12-05 只读参考了 [Ray LLMPerf README](https://github.com/ray-project/llmperf) 和 [NVIDIA AIPerf README](https://github.com/ai-dynamo/aiperf)。前者强调 token 间延迟、每请求/系统生成吞吐与 tokenizer 计数；后者展示 TTFT、请求延迟、ITL、请求/token 吞吐，并提供按时间测试及本地 tokenizer 的说明。

这些资料用于指标与能力设计，不表示本项目已集成其实现、复现其性能或沿用所有指标定义。AI-PERF 面向通用 AI 组件；流式事件、token 来源和工作流边界需由具体协议适配器解释。核心运行时不因此引入 Ray 或在线模型下载。

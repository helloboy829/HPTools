# 15 Codex 与 Claude Code 并行开发分工

> 2026-12-05 用户调整：CC 不再参与，后续全部由 Codex 接手，包括 workflows 及原 CC 测试范围。以下文件归属和启动文本仅保留历史；不再阻止 Codex 修改这些模块。当前接手计划见 [统一开发计划](development/unified-execution-plan.md)。

## 1. 本轮目标与责任

本轮先交付可验证的后端执行链路：单接口和“上传 → 提取 ID → 调用业务接口”。Claude Code（下称 CC）负责请求绑定、响应提取、单次工作流；Codex 负责真实 HTTP、受控附件读取、结果持久化，以及后续效果重试/检查点协调。Windows/Linux 共享核心，页面和 Worker 在闭环后接入。

这是开发任务书，不代表两端开发进程已经启动。需求基线与本任务书由 Codex 先提交推送，CC 应以该共同基线开始；后续不得清理、覆盖或把其它人的修改收入自己的提交。

## 2. 文件归属

| 开发者 | 本轮主要修改范围 | 不修改 |
|---|---|---|
| CC | 新建 `src/aiperf/workflows/`、`tests/unit/test_workflow_*.py`、`docs/development/cc-workflow-delivery.md` | transport、persistence、coordinator、现有 engine/requests/datasets/assets、pyproject、全局规格、Schema、CHANGELOG |
| Codex | 新建 `src/aiperf/transport/`、`src/aiperf/persistence/`、后续 `src/aiperf/application/`、对应独立测试 | CC 工作流目录及其测试/交付说明 |
| Codex 集成阶段 | 接口适配、本地 mock HTTP 全链路测试、依赖锁/包配置、全局规格与版本整合 | 不在 CC 未完成时改其工作文件 |

确需调整共享模型时，先在各自交付说明列出具体建议；第一轮通过新模块/适配器保持现有接口不变。目录名称不是要求全量搭空骨架，只创建当前实际使用的文件。

最稳妥的工作方式是独立工作树，在已推送的统一基线提交上开发。若用户在同一目录启动两个工具，也必须严格按表独占文件，不运行 git reset/clean/checkout 还原其它修改、不批量 git add、不互相格式化目录。CC 不新建覆盖旧规格的设计文档。

## 3. 共享边界：工作流执行器不直接发 HTTP

CC 的 `WorkflowRunner` 通过调用方注入的 `send_step` 回调执行步骤。CC 测试用假回调；Codex 测试真实 HTTP 客户端；集成时加一层适配器，无需等对方完整模块才能开发。

建议接口位置固定为 `aiperf.workflows.models` 和 `aiperf.workflows.runner`，本轮约定：

```python
# CC 提供的轻量响应事实模型
@dataclass(frozen=True, slots=True)
class StepResponse:
    http_status: int | None
    headers: tuple[tuple[str, str], ...] = ()
    body_json: object | None = None
    protocol_complete: bool = True
    error_code: str | None = None

# 调用边界：一次调用表示该步骤的一次网络尝试
SendStep = Callable[[RequestStep], Awaitable[StepResponse]]
```

`RequestStep` 复用现有 `aiperf.requests.models`；回调收到的是已完成显式业务字段绑定的请求值，不是原始 cURL。回调抛出 `AIperfError` 时转为该步骤失败的稳定错误码；不保存异常原文；`CancelledError` 原样向上传播，不能转换为成功或继续后续步骤。

`StepResponse` 只是必要的执行/提取事实，不是完整业务输出存储。Codex 传输/产物服务负责原始正文和附件流，不能通过此 DTO 一次性传全部文件/响应。body_json 为显式解析的 JSON；JSON null 与缺少可解析 JSON 在具体提取中有确定诊断，不自动二次解析字符串 JSON。

### 3.1 multipart 文件边界

工作流只保存/传递受管理资产 ID，不读取路径。对于工作流已绑定的 `MultipartPart(is_file=True)`，value 使用 `AssetRecord.asset_id`，filename 只作展示文件名。原始 cURL 的路径提示必须先被显式文件绑定替换，不能直接交给传输层。

Codex 为传输注入当前 Run 允许的 asset_id → AssetRecord/AssetStore 解析器；未知 ID、未绑定路径提示、越界引用在请求发送前拒绝。multipart parts 的顺序、同字段多个文件必须保留。该约定只针对新的工作流输出，不修改现有 cURL 导入模型对 value 的路径提示语义。

### 3.2 凭据与响应头

CC 保留 `{{secrets.NAME}}` 引用，不负责读取本机秘密或将真实秘密塞入结果。Codex 在发送边界使用本机 provider 解析已声明引用，先记录脱敏业务输入，再发送；发现缺少声明引用或不支持的模板时失败，不将未展开占位符发给目标。

响应头在工作流里仅用于明确声明的提取，不默认持久化。Authorization/Cookie/Set-Cookie 等敏感值与所有响应正文不能通过 dataclass repr、错误消息或交付日志泄露；CC 对含业务正文/提取变量的字段设置安全 repr 或自定义摘要。完整脱敏与导出策略由 Codex 统一实现。

## 4. CC 第一批任务：单次工作流核心

开始前按根 AGENTS.md 阅读全部规格，特别 12、13、14 和本任务书，先输出对现有代码的理解、模型/模块边界、风险和短计划；随后在已明确范围内实现，不重新等待产品总设计确认。

### CC-1：显式绑定和依赖校验

在 workflows 内新建经过验证的 WorkflowSpec、StepBinding、ResponseExtraction、步骤/事务结果。允许包装现有 RequestSpec，不修改 RequestStep/RequestSpec 本身。

第一批实现：

- 数据源为当前 DatasetCase 或已完成前序步骤的命名提取值；同一源可绑定多个目标。
- JSON body 目标使用严格 RFC 6901 Pointer，支持对象/数组、含点字面 key 和 `~0`/`~1`；query/header/multipart 通过有序项索引定位，不用字典吞重复键。
- 整值 identity 保留 JSON 类型，显式 json_string 转换才序列化；缺失与 null 分开，禁止自动二次解析。
- multipart 文件显式绑定当前用例的受管理 asset_id，多文件用稳定顺序的多个 part 表达；不打开文件，不把 cURL 路径当已授权资产。
- 检查重复 step_id、空定义、未知步骤、前向引用、依赖环、重复/祖先冲突目标、非法 Pointer、数组索引和类型不兼容。未知模板/编码失败必须明确报错，不留占位符执行。
- 深复制原始请求 body/用例值，不能修改模板、DatasetCase 或上一事务的容器。

### CC-2：响应提取

- JSON body 用显式 Pointer；可配置响应头按不区分大小写名称提取，重复头策略明确，歧义不得随意取最后一项。
- `/id`、`/data/id`、不透明字符串、数组、空值、缺失和错误类型都有确定行为；必需 file_id 缺失/空值阻止后续步骤。
- 字符串 JSON 默认保持字符串，不根据内容递归解析。
- 提取/诊断有界，不回显响应、凭据、路径或异常原文。首版不用任意脚本、正则求值或组件专用硬编码。

### CC-3：单次串行工作流

- 每个事务一次创建独立上下文，身份包含 run_id/request_index/case_id/cycle_index/attempt_index。
- 依次绑定请求、调用 send_step、检查显式 HTTP 允许范围/协议完成/执行错误、提取并继续；不进行 expected、关键词或语义评估。
- 第一步执行/提取失败，后续步骤记录 skipped 与稳定原因；保留已有步骤事实。
- 正式网络步骤只尝试一次；效果重试由外层 Codex 协调器创建新 attempt，CC 不添加步骤级自动重试。
- 注入整体时限/取消，上游取消及时传播；不得创建遗留异步任务或吞掉 CancelledError。
- 当前只执行完整串行链路，不提前实现 call_only 缓存、断点存储、ID 续期、轮询或请求数/时长调度；这些由外层后续适配，模型不要把所有能力伪装为已支持。

### CC-4：验收与交付

最少覆盖：单请求；一个 question 替换两处；带点 key/字符串 JSON；上传提取 ID 再调用；数组/多文件绑定；并发乱序响应不串 ID；重复调用不修改模板；提取失败后 skipped；HTTP/协议失败；回调异常安全；取消/超时不继续发送；每步骤调用计数最多一次；结果 repr 不含秘密或原始响应。

测试使用合成数据和假 send_step，不调用真实内网接口。输出 `docs/development/cc-workflow-delivery.md`：公共 API/示例、修改文件、测试命令/结果、平台证据、已知限制和适配建议。第一批交付后先等集成结果，再扩展智能导入覆盖；不要顺手开发 UI、重试或传输层。

## 5. Codex 并行任务与后续衔接

### CX-1：真实传输

aiohttp 单次发送、JSON/form/text/binary/multipart、受控资产流、超时与资源清理、允许目标/重定向策略、有限响应缓存与完整消费。HTTP mock 服务核对真实字节、重复项、多文件和取消；底层禁止隐式重试。正式方案以 12–14 规格为准，不能直接照搬旧传输设计的“读到上限就按成功结束”。

### CX-2：结果产物与持久化

实际业务输入/输出流式落盘，逐条 step/attempt 记录追加提交，快照和文件哈希关联，日志/输出脱敏。IO 大小/磁盘失败不假报完整采集；不依赖 Web 或 Windows 数据库连接。

### CX-3：集成与效果恢复

将真实传输适配为 CC 的 send_step，验证“上传 → ID → 调用 → 输入输出产物”。在此基础上实现模式策略、有界效果重试、CheckpointStore/恢复计划、失败子 Run、结果导出。禁止在单次工作流内部和外层重复套重试。

### 后续批次

- CC：通用 cURL 方言/选项诊断、混合文档候选选择与映射推荐；届时再单独移交 `requests/curl_import.py` 文件归属。再后续可负责页面请求编辑/工作流连接界面。
- Codex：性能 count/duration、测量范围默认完整链路且可调、指标与协议、管理 API/持久化；双方再按接口拆分 Vue 页面和 Worker。
- 不将全部前端交给 CC 作为第一批：核心契约与接口还未稳定，先做页面会增加返工。

## 6. 可直接交给 Claude Code 的启动文本

```text
项目目录 D:\code\HPTools。请按根 AGENTS.md 阅读全部规格，重点 docs/12_*、13_*、14_* 和 docs/15_PARALLEL_DEVELOPMENT.md。

你负责本任务书 CC-1～CC-4：显式请求绑定、响应提取、每事务隔离的单次串行工作流和测试；Codex 并行负责 HTTP/产物/恢复。只修改 src/aiperf/workflows/、tests/unit/test_workflow_*.py 和 docs/development/cc-workflow-delivery.md。复用现有 RequestStep，通过注入 send_step 回调执行，不导入 aiohttp/FastAPI，不读本机文件，不做重试，不修改共享现有模块/全局规格/依赖/Schema。

先输出简短理解、接口/风险与实施计划，随后直接实现明确范围。不得覆盖当前未提交修改，也不要批量提交其它文件。完成后提供公共 API、修改清单、测试命令/结果与限制，供 Codex 集成。工作流执行器还未存在，不能把已有步骤模型误认成已实现能力。
```

当前本机验证可用 Python 为 `D:\software\conda\envs\llamafactory\python.exe`（3.11.11），默认 python 为 3.9，不符合要求。PowerShell 测试前设置 `$env:PYTHONPATH = 'src'`。只读引用示例和规格，不读取/提交真实内网凭据材料。

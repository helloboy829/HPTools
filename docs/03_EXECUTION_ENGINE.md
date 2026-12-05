# 03 执行引擎、并发与指标

## 1. 目的和状态

本文件统一 Windows 和 Linux 的执行语义。2026-12-05 用户明确：效果模式逐用例采集；性能模式复用数据，在固定并发下按请求数或持续时间停止。该要求取代 2026-11-19 的首期仅固定请求数范围。并发硬上限 100、共享核心不变。旧 FixedConcurrencyRunner 保留回调语义；新的本地 EffectCoordinator/PerformanceCoordinator 已接通真实工作流、效果恢复及 count/duration 循环，两种测量范围可配置。SSE/AI 指标、完整 Run 状态机与跨端包尚未交付。完整流程见 [12 工作流](12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)，本批准确范围见[执行层交付](development/unified-execution-delivery.md)。

## 2. 运行配置

建议 Run 配置字段：

| 字段 | 建议类型/范围 | 说明 |
|---|---|---|
| `test_kind` | `effect` / `performance` | 效果采集与性能分别设置保存策略 |
| `stop_condition` | effect 为 `dataset_once`；performance 为 `request_count` / `duration` | 次数与持续时间互斥，不能静默忽略任一条件 |
| `request_count` | 正整数，上限待确认 | 仅 request_count 条件使用，失败尝试也计数 |
| `duration_seconds` | 有限正数，上限待确认 | 仅 duration 条件使用，如 600 秒；是派发时间窗 |
| `concurrency` | 整数 1..100 | 最大同时在途逻辑事务数；服务端再次校验 |
| `request_timeout_seconds` | 正数，上限待确认 | 单个 HTTP 尝试的整体期限 |
| `connect_timeout_seconds` | 正数且不大于总超时 | 建连期限，便于区分连接故障 |
| `warmup_count` | 首期必须为 0 | 预热尚未实现；非零值在配置校验阶段拒绝，避免静默忽略 |
| `dataset_mode` | effect 为 `sequential`；performance 为 `cycle` | 复用不可变版本，随机带种子属于后续 |
| `retry_policy` | 效果 `none` / `bounded`；性能强制 `none` | 效果次数含首发、间隔有界；性能最多一次，不因失败重发 |
| `recovery_policy` | 效果支持；性能关闭 | 效果检查点恢复/失败续跑，性能中断另建 Run |
| `measurement_scope` | 默认 `end_to_end`；可选 `call_only` | 用户决定上传是否属于正式测量，范围固定到快照 |
| `max_response_bytes` | 正整数，需配置 | 内存缓存上限，与完整响应读取/落盘总量限制分开；见第 7 节 |
| `in_flight_grace_seconds` | 有限正数，需配置 | duration 到点后的有限收尾窗口；超限记录不完整 |

配置值必须在 API、CLI 和包导入路径复用同一模型验证。客户端界面限制不能代替服务端限制。

## 3. 首期执行模型与建议停止语义

**效果采集：** 默认将所选数据集顺序遍历一次，不循环；未提供 expected 时效果状态为未评估。逐条保存业务输入输出和失败事实。

**性能测试：固定并发（闭环并发模型）+ 二选一停止条件。** 同时最多 `concurrency` 个在途事务，完成后补发。按量模式派发到 request_count；按时模式循环数据直到 duration_seconds 截止。不是固定 RPS。

建议 duration 以首个正式派发的单调时间 t0 起算，在 `[t0,t0+duration)` 派发，每次补发前检查截止点；到点进入 finalizing 而非 cancelled。在途请求受原超时及显式收尾宽限共同限制。报告分别保存派发窗口、收尾时间、总墙钟时间和停止原因。空数据集启动前拒绝，不能空循环到截止。

- 按量模式总事务数为 `request_count`，失败也消耗次数；按时模式最终数量由实际调度决定，不要求事先猜测。
- 性能数据按稳定 ordinal 循环；100 条运行 300 次为三轮。记录 case_id、request_index、cycle_index 与唯一样本数，效果模式只遍历一次。
- 效果支持可配置有界重试，逻辑用例与 attempt/HTTP 步骤分开计数；性能强制不重试，客户端/协议/步骤层均不能隐式重放或补成功数。具体恢复与副作用规则见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)。
- 首期不保证恒定到达率；报表必须显示“固定并发”而不是称为固定 RPS。
- 一次多步骤流程默认以一个逻辑事务计数，每个步骤另计请求级指标；整体事务时延是从首步开始到最后必要步骤完成的时间。该口径须评审确认。
- 对上传后调用场景，建议按上述事务口径区分端到端或仅业务调用；300 个成功两步事务对应 600 次 HTTP。准备上传、ID 有效期、跳过步骤与 TTFT 起点必须明示，详见 [13 工作流规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)。
- 按配置规则判断业务结果；业务失败的 HTTP 请求仍是已完成事务，不算传输错误。

## 4. 执行生命周期和状态机

```text
created → validating → queued → running → finalizing → completed
                   ↘ failed       ↘ failed       ↘ failed
                                   ↘ cancelling → cancelled
                                   ↘ interrupted
```

建议状态定义：

- `created`：已保存配置，尚无 Run。
- `validating`：检查请求、数据集、目标授权、并发、凭据引用和文件。
- `queued`：校验完成，等候执行资源。
- `running`：事务正在调度或在途。
- `cancelling`：停止派发新事务；已在途请求按取消策略结束。
- `finalizing`：写入尾部结果、汇总、文件和包。
- `completed`：正常耗尽任务。
- `failed`：运行前校验或引擎级不可恢复失败；需错误码和原因。
- `cancelled`：收到取消后完成清理。
- `interrupted`：进程/容器非正常终止且无法确认已完整结束。

终态不可回到运行态。重复取消应幂等。WebSocket 断连不能更改 Run 状态。

## 5. 时延定义

每个单步 HTTP 请求建议记录以下时点，精度使用单调时钟计算时长：

1. `scheduled_at`：Engine 决定该事务可执行。
2. `started_at`：HTTP 请求开始发送前。
3. `response_headers_at`：收到响应头（若传输库提供可靠钩子）。
4. `completed_at`：响应体/协议正常结束；若因超限、取消或超时提前终止，应同时记录失败/不完整，不能作为完整成功样本。

建议指标：

- **端到端请求时延**：`completed_at - started_at`，包含客户端接收响应体时间，不包含 Engine 等待调度时间。
- **调度等待时间**：`started_at - scheduled_at`，用于识别本地排队。
- **TTFB**：首个响应体字节到达时间减 started_at；只有传输库能提供可靠时点时才展示。
- **响应头等待**：`response_headers_at - started_at` 单独命名；TTFB 按首个响应体字节到达计算，不将响应头时点混为正文首字节。
- **TTFT**：开始发送至首个非空生成内容事件到达。排除 SSE 心跳、role、开始/工作流状态事件；流式事件能力是前提，blocking 接口为不可测。
- **ITL/TPOT 与 token 吞吐**：需可信 token 数及时间归属；标明 server_usage/local_tokenizer/unavailable。分块不一定是一 token，事件间隔与逐 token 延迟分开；不可测不填 0。
- **事务时延**：多步骤事务从首步开始到成功结束或失败停止的时间；并行分支若未来支持，需定义关键路径口径。

失败请求仍可有已观测时延；连接前失败应无 HTTP 状态码。

## 6. 指标定义

建议所有聚合指标带有统计时间窗与样本数量。

| 指标 | 建议定义 |
|---|---|
| `scheduled_count` | 已进入 Engine 调度的逻辑事务数 |
| `completed_count` | 正常得到终止状态的事务数，包含 HTTP/业务失败 |
| `success_count` | 满足传输/HTTP/协议完整及必需工作流步骤要求的事务数；性能不检查答案正确性 |
| `failure_count` | 终止但不成功的事务数 |
| `cancelled_count` | 被取消且未正常结束的事务数 |
| `in_flight_count` | 当前在途事务数 |
| `success_rate` | `success_count / completed_count`；无分母时为 null |
| `throughput_completed_per_sec` | 完成事务数除以从首个开始到最后完成的运行时长 |
| `throughput_success_per_sec` | 成功事务数除以同一运行时长 |
| `latency_ms` | 每事务/步骤时延样本及 min/mean/median/p90/p95/p99/max |
| `http_status_counts` | 按 HTTP 状态码计数 |
| `error_counts` | 按统一错误类别计数 |
| `validation_failure_counts` | 按校验规则 ID 和失败原因聚合 |

建议百分位采用 nearest-rank：排序后取 `ceil(p * n)` 位置（索引从 1 起）；空样本为 null。小样本仍可显示百分位，但报告必须显示样本数。是否采用 HDR histogram 或流式近似算法待确认；若任务规模大，禁止无限保留所有样本于内存。

`run_duration_seconds` 建议取第一个正式事务启动到所有已派发事务终止，包含收尾。全 Run 吞吐以该完整窗口为分母；如提供派发窗口内吞吐，分子只能包含该窗口内完成的请求，不能将收尾完成数除以 600 秒。另存 dispatch_duration_seconds、drain_duration_seconds 和 stop_reason。成功率、延迟和 token 统计分别标明样本数/过滤条件；无法观测为 null 并附 reason。

通用指标之外按能力提供 TTFT/ITL/TPOT、输入/输出 token 数、单请求输出 token 速率和系统输出 token 吞吐。服务端总 token、最终答案 token、客户端字节数不可混用。样例 blocking 返回的 0 token usage 不足以证明可计量；服务端 elapsed_time 单独保存，不代替客户端耗时。

## 7. 业务校验

建议校验分阶段：

1. HTTP 层条件：状态码允许列表、必要响应头。
2. 响应字段条件：JSON Pointer 等明确路径、存在/不存在、相等/包含、数值范围。
3. 多步关联条件：前一步字段提取并填入后续步骤。

效果采集可用明确规则检查组件执行状态；答案正确性仍可在外网评估。性能不运行 expected/关键词/语义等内容校验，只读取判断协议完成、提取必要步骤变量和计算指标的事实。执行所需字段缺失、格式错误、协议未完成或超限必须分类，不能假报成功。两种模式均不执行任意脚本或默认调用模型裁判。

HTTP/协议执行成功与答案正确分开。效果模式可无 expected 先采集，在独立外网评估；业务规则缺失时记录未评估，不推定语义正确。原始业务输出与可选提取答案都可保留，不能只保留 HTTP 200。

效果正文流式写入受控产物，日志不载正文；性能默认仅存轻量事实。内存缓存达到 max_response_bytes 后，必须继续受控消费响应至协议结束或明确标为超限失败；不能提前停止读取并计算为完整成功。效果采集容量不足/截断要显式标记，不能宣称完整导出。具体上限待确认。

## 8. 错误分类

建议统一类别：

| 类别 | 示例 | HTTP 状态 |
|---|---|---|
| `DNS_ERROR` | 域名无法解析 | null |
| `CONNECT_ERROR` | 拒绝连接、无法建立连接 | null |
| `TLS_ERROR` | 证书校验或 TLS 握手失败 | null |
| `CONNECT_TIMEOUT` | 建连超时 | null |
| `REQUEST_TIMEOUT` | 整体请求超时 | null 或库给出的响应状态 |
| `CONNECTION_RESET` | 对端/中间设备重置 | null 或已收到状态 |
| `HTTP_STATUS_FAILURE` | 响应状态不满足规则 | 实际状态码 |
| `VALIDATION_FAILURE` | 业务响应规则失败 | 实际状态码 |
| `REQUEST_BUILD_ERROR` | 变量缺失、文件引用无效 | 通常为 null |
| `PACKAGE_VALIDATION_ERROR` | 包结构/版本/散列非法 | 不适用 |
| `CANCELLED` | 用户取消 | 可有部分响应信息 |
| `ENGINE_INTERNAL_ERROR` | 未预期引擎异常 | 可能为 null |

错误中可存脱敏后的短说明、稳定错误码和可安全复现的上下文；不得保存 Authorization、Cookie、Token 或完整秘密响应。

结果模型约定：HTTP 不合格或业务校验失败的事务仍是 `completed`，必须带 `error_code`（如 `HTTP_STATUS_FAILURE`、`VALIDATION_FAILURE`），`HTTP_STATUS_FAILURE` 还必须带实际 `http_status`。传输/引擎级失败记为 `failed`，取消记为 `cancelled`；非 `completed` 结果不得标记 `success`。成功结果不得携带 `error_code`。

## 9. 取消、重试与资源回收

- 取消后停止创建新事务；正在途中的请求应发起取消并等待有限清理时间。
- 已结束结果先持久化，再发进度事件。
- 单个请求异常不得使其他独立事务丢失结果；引擎级异常需以明确 Run 终态结束。
- HTTP 客户端会话、连接器、文件句柄、临时目录必须在 Run 结束/取消/失败时关闭。
- 效果有界重试/续跑保持 logical case、attempt、step 与产物关联，不以耗时评判效果；检查点先提交产物再标成功，恢复不重置预算。性能强制 retry=none/max_attempts=1，不自动恢复连续压测，完整保留失败与 interrupted 结果。详见 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md)。

## 10. 事件模型

建议 Engine 产生只追加的领域事件：`run_started`、`progress_updated`、`request_completed`（可按采样或批量推送）、`validation_failed`、`run_cancelling`、`run_finished`。事件消费者可持久化、展示或汇总；UI 事件传输不得成为执行正确性的唯一来源。

## 11. 待确认

1. 恒定 RPS 或递增负载是否后续增加；持续时间已进入首期要求。
2. 多步骤流程是否以整个事务作为成功率和吞吐主口径。
3. 预热、重定向和连接复用细则；效果重试的具体预设次数/间隔。效果支持重试和性能禁重试已确定。
4. 百分位算法、最大请求数/运行时长和结果存储容量。
5. 超时究竟是整体时限还是各步骤独立时限。
6. 响应体最大读取量、压缩响应和流式响应如何统计。

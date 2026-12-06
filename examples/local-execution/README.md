# 本地执行示例

这是可由 Python CLI 读取的 `aiperf-local/1` 配置，不是离线任务 ZIP 协议。所有地址、正文和附件均为合成示例，容量/超时只是示例参数。

先复制本目录到数据目录，根据实际接口修改 `effect.json`：目标 origin/base_url、上传/业务路径、认证头形式、响应 ID Pointer、请求体与绑定。确认是已授权目标后将 `authorization_acknowledged` 设为 true。原样示例会拒绝执行，不会访问 `.invalid` 地址。

`credential_env` 只保存环境变量名称。`AIPERF_API_KEY` 应在当前进程环境中由本地方式配置；如果接口需要 Bearer，则变量值应包含完整 `Bearer ...`。不要把真实值写入示例、配置或命令历史。

在 Python 3.11+ 且已安装项目依赖的环境中运行，参数使用**绝对路径**，数据/附件路径则相对于配置文件目录：

```powershell
$env:PYTHONPATH = 'D:\code\HPTools\src'
python -m aiperf run --config 'D:\test-data\local-execution\effect.json' --workspace 'D:\aiperf-runtime'
python -m aiperf inspect --run-id effect-example --workspace 'D:\aiperf-runtime'
python -m aiperf resume --config 'D:\test-data\local-execution\effect.json' --workspace 'D:\aiperf-runtime'
```

`run` 拒绝覆盖已有 Run；`resume` 只适用于效果，同一快照下跳过已成功项。当前例子关闭重试，因此已耗尽预算的失败项不会通过 resume 重新请求。

效果自动重试示例，替换配置中的 `retry`（从头重放包括再次上传，需确认接口允许）：

```json
{"max_attempts":3,"delay_seconds":1,"max_delay_seconds":5,"backoff":"exponential","retryable_conditions":["CONNECT_ERROR","CONNECT_TIMEOUT","CONNECTION_RESET","REQUEST_TIMEOUT","HTTP_429","HTTP_503"],"replay_from_start":true}
```

次数包含首发，支持 1..100；最大等待不超过 86400 秒，这是本版本工程限制。未命中的类别不重试，不因答案质量重试。恢复保留预算及下一次等待时间；在途/中断 attempt 保留不确定状态，只有明确允许从头重放且仍有预算时继续。

预算耗尽后，将配置中的 `run_id` 改为新值，例如 `effect-retry-001`，保持源用例/工作流/目标一致，再显式创建失败子 Run：

```powershell
python -m aiperf rerun-failed --parent-run-id effect-example --config 'D:\test-data\local-execution\effect.json' --workspace 'D:\aiperf-runtime'
```

只执行父 Run 的失败/未完成用例；父记录保持原样，子 Run 保存 parent/root、父快照哈希与来源 attempt。当前子 Run 的 resume 使用同一份源数据配置。尚无跨 Run 合并导出。

性能复用同一份 dataset/workflow/asset_inputs：将 `test_kind` 改为 `performance`、`run_id` 换新值，**删除 effect**，添加：

```json
"performance": {
  "concurrency": 4,
  "transaction_timeout_seconds": 180,
  "drain_timeout_seconds": 180,
  "request_count": 300
}
```

按时长执行时删除 request_count，改为 `"duration_seconds":600`；两个条件严格二选一。count 是逻辑事务数，两步成功事务会产生两次 HTTP。失败也占计划次数，不重试、不补成功数。时间到点停派发，收尾超限取消在途。重复性能必须用新 run_id，禁止 resume。

默认完整链路。选择仅业务调用时在 performance 添加以下字段，准备阶段逐用例上传一次，正式阶段仅从 call 步骤开始：

```json
"measurement_scope":"call_only",
"call_only_start_step":"call",
"remote_ids_reusable":true,
"prepared_ttl_seconds":600
```

这表示用户明确确认 ID 可在本次 Run 内复用及本地保守有效期；程序不会自动验证服务端有效期。准备失败或到期停止，不自动重新上传。准备次数/耗时单列；ID 只在内存中复用，不跨 Run 缓存。

`workspace/runs/<run_id>/run.sqlite3` 保存快照、attempt/step 和产物引用；`responses/` 保存凭据脱敏后的实际业务输入和原始业务输出，失败输出也保留。使用记录中的 storage_ref 与哈希关联，不能靠文件顺序猜测。inspect 只输出轻量记录，需 Run 未被其它执行者占用。`summary` 可重建轻量统计，`export-capture` 可导出独立采集包。

本地 CLI 采用配置的 max_cases 限制后将用例载入内存，以支持循环；附件和响应流式处理。单产物/响应有上限；本例 `effect.max_capture_bytes=268435456` 限制单 Run 的输入输出和残留暂存逻辑字节（256 MiB），并发共享，恢复时重数已有文件。它不限制 SQLite、全局附件库或整个磁盘，也不自动清理历史。性能使用轻量 SQLite 持久化，正式时间窗包含调度/记录成本；`summary` 提供事务时延 P50/P90/P95/P99（nearest-rank，含已完成失败，排除取消）及持久化连续计时下的吞吐；没有连续计时时返回 null 和原因。准备阶段请求、耗时与错误单列。本版本尚无压测端开销校准、SSE、token 吞吐或 TTFT。

## 汇总与采集包

以下命令不发送目标请求；Run 必须未被其他进程占用。先将随示例提供的 `package-limits.json` 复制到配置目录并按容量调整。示例包上限为 20,000 个成员、单文件 64 MiB、展开总计 512 MiB、ZIP 520 MiB、压缩比 100；这些是示例参数，不是产品默认值。

```powershell
python -m aiperf summary --run-id effect-example --workspace 'D:\aiperf-runtime'
python -m aiperf export-capture --run-id effect-example --workspace 'D:\aiperf-runtime' --output 'D:\exports\effect-example.zip' --limits 'D:\test-data\local-execution\package-limits.json'
python -m aiperf validate-capture --package 'D:\exports\effect-example.zip' --limits 'D:\test-data\local-execution\package-limits.json'
```

采集协议为 `aiperf-capture/1.3`；包含源快照/数据集、全部 attempts/steps、逐用例逻辑结果、输入输出与轻量统计。业务内容只进入专用采集包，summary 不读取正文。验证端仅需包与限制配置，不需要工作区、凭据或目标网络；不会执行快照或解压产物。

默认不带原始附件。需要携带用例/工作流引用的受管理附件时显式增加 `--include-assets`。默认拒绝已登记文件的缺失或损坏；需要带出可用部分时增加 `--allow-missing`，缺失引用保留原哈希和大小并标记 available=false，不能当作完整采集。已存在的输出不覆盖，失败不留下目标 ZIP，也不会重新调用接口。

单产物上限与 Run 采集配额都进入快照。旧配置省略总配额仍可使用；同一 Run 恢复不能改变原配额。超限不重试，停止新用例/新 attempt，保留已完成及部分产物；要调整额度并重跑未完成项，应使用新的 run_id 和 `rerun-failed`。不要删除历史产物来凑容量。跨 Run 合并导出、自动保留/清理及任务/结果包仍未实现。

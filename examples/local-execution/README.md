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

`workspace/runs/<run_id>/run.sqlite3` 保存快照、attempt/step 和产物引用；`responses/` 保存凭据脱敏后的实际业务输入和原始业务输出，失败输出也保留。使用记录中的 storage_ref 与哈希关联，不能靠文件顺序猜测。inspect 只输出轻量记录，需 Run 未被其它执行者占用。当前还没有标准效果采集 ZIP 导出命令。

本地 CLI 采用配置的 max_cases 限制后将用例载入内存，以支持循环；附件和响应流式处理。单产物/响应有上限，Run 总磁盘配额和自动清理尚待实现。性能使用轻量 SQLite 持久化，正式时间窗包含调度/记录成本；本版本尚无压测端开销校准、SSE、token 吞吐、TTFT 或百分位聚合。

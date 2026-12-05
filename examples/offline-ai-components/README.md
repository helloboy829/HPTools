# 离线 AI 组件输入示例

这些文件仅演示推荐目录与数据类型，使用保留的 `.invalid` 域名和虚构业务数据，不包含真实内网地址或凭据。不能直接作为可运行任务包；当前尚无完整 HTTP/绑定/UI 执行链路。

- `chat/request.curl` 配合 `chat/cases.jsonl`：每行一条问题；将 `/values/question` 同时绑定到 body 的 `/query` 与 `/inputs/userinput.query`。
- `forecast/request.curl` 配合 `forecast/cases.jsonl`：将三个 values 字段绑定到 body 的 `/inputs/anchor_date`、`/inputs/weather`、`/inputs/holidays`。后两个字段保持字符串，不自动变成数组。
- 每个场景的 `bindings.json` 明确上述源/目标位置，遵循 1.1 任务草案的 bindings 格式；当前只作为可校验的设计示例，尚无绑定执行器。
- [upload-workflow](upload-workflow/README.md) 展示上传文件返回 ID 再调用业务接口。它是两条请求与响应样例，尚非可运行的工作流配置；不要将其占位符直接发给接口。
- `policies/effect.json` / `policies/performance.json` 是 1.2 独立模式策略草案示例，分别展示有界效果重试/恢复和性能单次执行；其中次数/间隔为示例参数，不是已确定默认值。尚无运行时策略执行器，默认完整链路及范围调整见[14 规格](../../docs/14_MODE_POLICIES_AND_RECOVERY.md)。
- `Authorization` 中的引用表示整个认证头值由本机秘密提供器提供；配置真实值时包括服务要求的认证前缀。不要把秘密放到 cases 文件。

将 `.invalid` 地址替换为获授权的目标后，仍须检查草稿和绑定；导入本身不会发请求。`--location` 会保留为待审核意图，不会直接允许跨主机重定向。

100 条效果数据可由 100 行 JSONL 表达，每个 case_id 唯一。效果模式遍历一次；性能模式循环同一数据集，300 次是三轮，按时间模式则循环直到派发窗口结束。这些执行模式仍待实现。

附件放到场景目录下 `assets/`，在用例中用 `input_paths` 声明相对路径；不要把缺失文件当作可用输入。浏览器可上传数据/附件 ZIP，由后端生成不可变数据集版本。详细规范见[工作流规格](../../docs/12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)。

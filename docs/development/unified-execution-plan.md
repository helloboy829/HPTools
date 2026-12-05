# 统一接手：工作流、效果恢复与执行入口

用户已结束 CC 并行开发；检查基线 30ecc71，工作区干净，尚无 workflows 实现。

## 需求理解与架构

效果按 DatasetCase 逐条保存业务输入输出，不评答案质量；可配置有限重试，恢复跳过已提交成功项，预算不重置。性能循环同一数据，失败占用计划次数，所有层禁止重试。默认完整链路。

```text
CLI / 后续 API
  → EffectCoordinator / PerformanceCoordinator
  → WorkflowRunner（绑定、提取、每次独立上下文）
  → HTTP 适配器 → 已有 AiohttpTransport
  → RunStore（本地 SQLite 事实/快照）+ ResponseCapture（正文）
```

模型：WorkflowSpec 包装 RequestSpec；StepBinding 表达 dataset Pointer 或先前步骤命名变量到 JSON/query/header/form/multipart/text/binary 的目标，identity 保留类型，json_string 显式编码。ResponseExtraction 表达 JSON Pointer/响应头、类型、空值规则。TransactionIdentity 含 run/case/request/cycle/attempt。每个步骤留成功/失败/skipped 与安全错误码。

RunStore 使用每 Run 独立 SQLite 和本地文件锁，存不可变快照摘要、attempt 开始/结束、step 事实、输入/输出产物引用。完成产物后事务提交 attempt；恢复基于已提交身份，不依赖最后行号。文件锁由系统在进程退出后释放；不自动删除看似过期的运行锁。

## 边界、风险与分期

1. 单次工作流、严格配置校验、真实 HTTP 与产物适配及测试。
2. 效果协调器：有限重试、取消、检查点、快照校验、预算保留和单执行者；失败子 Run、采集包导出后续独立扩展。
3. 可用执行配置/CLI；性能 count/duration 循环、轻量事实与明确测量范围。
4. 后续 UI、SSE 指标、离线 ZIP/Worker 和平台发行验证，不用基础层冒充这些能力。

重放策略本轮只支持显式允许从头重放，不跨 attempt 复用 file_id；超时/中断记录 uncertain，未允许重放不得恢复发送。次数/等待/容量由调用配置明确提供，不虚构产品默认上限；工程硬上限需文档列出。凭据只在内存注入，保存快照前拒绝明文认证字段，输入/响应清除已知秘密。

待实际接口核实：远端 ID 有效期/一次性语义、幂等规则、SSE 协议、轮询与输出文件下载、内网 CA 和真实部署版本。未核实前不自动缓存远端 ID，不猜测业务成功规则。

本地执行配置先使用独立版本 `aiperf-local/1`，不宣称兼容 1.0/1.1/1.2 ZIP 协议草案。新增模型均使用等价显式校验。Windows 实测，Linux 验证结果单列。

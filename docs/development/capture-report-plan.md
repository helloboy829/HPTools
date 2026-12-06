# 采集导出、历史汇总与产物配额计划

基线 e531262；本批在现有本地执行之上完成可携带的效果评估数据，不涉及 UI 或执行任务 ZIP。

```text
Effect/PerformanceCoordinator → RunStore + ResponseCapture
                                 ↓ 独占 Run 目录
                          SummaryService / CaptureExporter
                                 ↓
                         capture ZIP → CaptureValidator（只读，不执行/解压）
```

数据模型：独立采集协议 1.3，manifest/files、源快照、dataset、每逻辑用例 records、所有 attempts/steps、轻量 summary、inputs/outputs，以及用户显式选择的输入 assets。manifest 不列自身/checksums，checksums 列 manifest 与全部载荷，不列自身。每个产物保留大小/哈希/完整性；缺失与失败不可伪装为完整。

模块边界：packages 只处理受控文件和 ZIP；reporting 只读本地事实；persistence 维护可分页读取、摘要元数据及并发共享 CaptureBudget。CLI 增加 summary/export-capture/validate-capture，服务将来可由 Web/Worker 复用。

风险/约束：单 Run 独占锁防止导出与写入冲突；不打包 SQLite、锁、暂存或无关文件；默认拒绝缺失/损坏的已登记产物，不因导出失败重发接口。附件仅显式包含 Run 引用的受管理 ID。ZIP 校验拒绝路径逃逸、重复/大小写/Unicode 冲突、链接、加密、未知版本、清单/哈希不一致和大小/压缩比超限。

配额仅覆盖 Run 内 inputs/outputs 的 responses 与残留 staging 文件逻辑字节，不冒充数据库、全局 AssetStore 或整个磁盘容量限制。旧配置未声明总配额时保持兼容；示例将明确配置额度。恢复重新统计落盘字节，配额本身进入新 Run 快照；不自动删除历史尝试。

分期：先持久化分页/可重建汇总与配额，再 1.3 Schema/导出/独立校验，再 CLI/集成/故障测试与文档。采集包不是 1.3 可执行任务协议；任务/Worker 协议、Vue、SSE、跨 Run 合并导出后续继续实现。

容量、附件带出范围和数据保留周期由用户配置；不宣称能自动发现任意业务隐私。Windows 本地实测，Linux 验证单列。禁止向公网自动上传采集包。

实现与实际验收结果见 [capture-report-delivery.md](capture-report-delivery.md)。

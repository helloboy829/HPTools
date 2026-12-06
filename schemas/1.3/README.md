# 效果采集协议 1.3

这是独立的数据交换格式 `aiperf-capture`，不定义可执行任务或 Worker 协议。旧 1.0/1.1/1.2 草案保持原样。本协议不要求输入模型必须使用 UUID 作为 run_id；package_id 是系统生成的 32 位十六进制 UUID。

```text
manifest.json
snapshot.json
dataset.jsonl
records.jsonl       # 每逻辑用例一行，NOT_EVALUATED，首次成功 attempt 的选择
attempts.jsonl      # 所有失败、成功、中断尝试
steps.jsonl         # 每次尝试的步骤及输入/输出引用
summary.json        # 轻量事实汇总，不含正文
inputs/<id>.bin
outputs/<id>.bin
assets/<sha256>     # 用户显式包含、且源用例/工作流引用的本地资产
checksums.sha256
```

manifest.files 不列 manifest/checksums；checksums 列 manifest 与所有载荷，不列自身。源快照直接使用 `aiperf-local-effect/1` 的规范 UTF-8 JSON，含完整配置/源用例及 lineage，SHA-256 必须匹配 source_snapshot_sha256。dataset 必须逐行与快照 cases 一致，不执行任何快照内容。

采集状态与执行状态分开：`records.status=completed` 表示本地已提交执行成功；`collection_complete` 还要求所选 attempt 的全部步骤输入输出可用且完整。`all_cases_collected` 表示每个逻辑用例都有完整所选输出；`capture_complete` 进一步要求历史中所有登记产物也可用且完整。完整保留的历史 HTTP 失败不自动令 capture_complete=false；该标志不表示历史没有失败，也不表示效果评估通过。缺失或截断的已登记产物会使 capture_complete=false。

失败没有 HTTP 响应时 output 可为 null；部分响应仍可作为 `complete=false` 的实际文件携带。登记文件缺失/损坏默认拒绝导出；显式允许时保留原哈希/大小、`available=false`，包内不伪造文件，manifest.missing_artifacts 记录去重后数量。两种完整标志均按关联事实重算。

导出默认不包含原始输入附件；assets_included 明示选择，并不等于允许任意文件出包。仅包含当前快照 cases/workflow 中引用的受管理 asset_id，原始字节按 AssetRecord 验证；正文已屏蔽运行时已知凭据。该机制不替代业务隐私审查，不会自动上传外网。

运行时独立校验同时检查 Schema 等价字段、重复身份、步骤/attempt/逻辑用例关联、所选首次成功、源快照/数据集/汇总一致、所有载荷与哈希清单、路径/链接/压缩比/容量。JSONL 单行硬上限 16 MiB；包文件数、单文件、总解压字节、ZIP 字节和最大压缩比由 PackageLimits 明确提供。导出用 ZIP_STORED，避免普通重复内容产生高压缩比而被接收策略拒绝。

校验只读 ZIP，不执行任务，也不解压到磁盘。哈希用于完整性，不证明发送者身份。本版本不做父/子 Run 合并导出，也不提供标准任务包导入或 Linux Worker。

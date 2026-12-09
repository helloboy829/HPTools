# 采集包、历史报告与容量限制交付

日期：2026-12-06。基线：e531262。承接工作区已有的采集/报告实现，完成边界修复、回归验证和文档同步。

## 项目现状与本批范围

本地 Python CLI 已串联数据集、受管理附件、真实 HTTP、多步骤绑定/提取、效果采集/有界重试/恢复/失败子 Run，以及性能 count/duration 循环与 end_to_end/call_only 测量范围。本批补齐单 Run 效果数据的可携带导出、独立校验、历史统计和采集字节配额。

Windows Web/FastAPI/Vue、Dataset revision 管理、任务包 1.2 CLI/页面导出、SSE/AI 指标已交付；结果包/导入和 Linux Worker 按用户决定列入二期。完整离线发行/断网实机、GUI 全旅程及真实内网协议验收仍有缺口。M4/M5/M7 仍需按验收矩阵逐项核对，不能把单元测试通过等同于产品级验收。历史实现范围见 [统一执行层交付](unified-execution-delivery.md)。

## 模块与数据关系

```text
CLI → Effect/PerformanceCoordinator → WorkflowRunner → HTTP
                  ↓
           RunStore + ResponseCapture + CaptureBudget
                  ↓
         reporting.summarize / packages.export_capture
                  ↓
         aiperf-capture 1.3 ZIP → validate_capture
```

Run 包含逻辑用例、全部 attempts、各 attempt 的 steps 和输入/输出引用。记录与文件通过相对路径、大小、SHA-256 和完整性标志关联。效果最终逻辑结果选择首次提交成功的 attempt，保留失败和中断历史，始终标记 NOT_EVALUATED。

- `persistence/run_store.py`：分批读取 attempt/step，保存摘要和连续计时事实；RunStore 会话持有操作系统独占锁。
- `persistence/budget.py`、`capture.py`：多个采集器共享线程安全字节配额，重新打开 Run 时计入已有产物和残留暂存文件。
- `reporting/`：从 SQLite 执行事实重建报告，不读取输入输出正文。性能精确百分位使用临时 SQLite 排序，避免 Python 列表累积全部样本。
- `packages/`：受控导出、发布前自校验、独立只读 ZIP 校验，不执行快照、不解压产物、不发送目标请求。
- `cli.py`：增加 summary、export-capture、validate-capture。
- `schemas/1.3/` 与 `examples/local-execution/`：四份 Schema、独立采集格式说明、显式配额和包限制配置、运行命令。

## 行为与边界

采集 ZIP 1.3 包含 manifest、源快照、dataset、records、全部 attempts/steps、summary、inputs/outputs 和 checksums。只有显式指定 `--include-assets` 时才包含当前用例/工作流引用的受管理原始附件。不会打包 SQLite、锁、暂存目录或无关文件。

manifest.files 不包含 manifest/checksums；checksums 包含 manifest 和所有载荷，不包含自身。导出先写到输出目录同盘暂存，校验后无覆盖发布；目标已存在即拒绝，失败清理本次暂存，不重发任何接口。默认拒绝已登记产物缺失/损坏；`--allow-missing` 显式输出剩余数据，并保留缺失引用的原始哈希/大小和 available=false。

`all_cases_collected` 表示每个用例所选成功 attempt 的全部步骤输入输出完整可用；`capture_complete` 还要求所有已登记历史产物完整可用。完整保留的失败历史可以与最终完整采集并存，两个标志都不代表答案质量通过。父/子 Run 保留 lineage，但本版逐 Run 导出，不合并父子包。

校验同时检查路径/大小写/Unicode 碰撞、链接/加密/未知成员、版本、文件数、单文件/展开总量/ZIP 大小、压缩比、哈希、重复身份、步骤与 attempt/用例关联、错误状态、首次成功选择、完整性和全部效果统计。NUL 截断文件名、损坏 DEFLATE 流及重新计算哈希后的语义篡改也会拒绝。JSONL 单行上限 16 MiB；其他上限由 PackageLimits 显式指定。正常导出采用 ZIP_STORED。

效果总配额为可选的 `effect.max_capture_bytes`。旧配置未声明时保持兼容；声明后进入不可变快照，同 Run resume 不能修改。它覆盖 responses 和残留 .staging 的逻辑字节，不覆盖 SQLite、全局 AssetStore、导出 ZIP 或整个文件系统。配额不足时保留部分产物及其记录、停止新用例和新 attempt、唤醒等待重试的其他用例；不自动删除历史。在途请求仍按工作流/超时规则收尾。

效果汇总区分完成/失败/中断/未开始用例及尝试数、重试数、步骤和 HTTP 事实；产物字节只是登记值，标记 artifact_integrity=not_checked，包导出才检查实际文件。性能汇总按已完成且未取消的事务样本计算 min/max/mean/P50/P90/P95/P99，包含完成的失败事务，采用 nearest-rank；正式 HTTP、接收字节、状态和错误汇总与准备阶段请求/错误/耗时分开。仅在持久化连续计时可用且对应当前尝试数时计算吞吐，否则返回 null 与原因；空时延样本也返回 null。TTFT 明确不可测；未增加 SSE、ITL 或 token 计数能力。

## 收尾修复

1. 输入采集因容量/写入失败时，已发布的部分输入也登记到步骤，避免只剩无引用文件。
2. 一个并发用例触发总配额错误时，其他等待重试的用例会被唤醒并停止新 attempt，不再等待长重试间隔后继续派发。
3. 导出崩溃后遗留的 running 记录时，以 interrupted/INTERRUPTED 表达，不修改原始日志；逻辑错误码必须与所选历史一致。
4. 独立校验重建全部效果汇总，拒绝伪造计数、额外正文/字段及 ZIP 文件名歧义；损坏压缩流映射为安全的结构化错误。
5. 性能摘要持久化准备阶段事实，重建报告后仍能说明准备失败，且不混入正式负载时延/吞吐。

## 如何运行

使用 Python 3.11+，具体配置、目标授权、凭据环境变量和绝对路径命令见 [本地执行示例](../../examples/local-execution/README.md)。

```powershell
$env:PYTHONPATH = 'D:\code\HPTools\src'
python -m aiperf summary --workspace 'D:\aiperf-runtime' --run-id effect-example
python -m aiperf export-capture --workspace 'D:\aiperf-runtime' --run-id effect-example --output 'D:\exports\effect-example.zip' --limits 'D:\test-data\local-execution\package-limits.json'
python -m aiperf validate-capture --package 'D:\exports\effect-example.zip' --limits 'D:\test-data\local-execution\package-limits.json'
```

所有示例数值都是可调整样例，不冒充已冻结产品默认值。采集包保留业务数据，已知运行凭据按既有捕获规则屏蔽；原始附件按字节保留，工具不自动识别其中的业务隐私或未知凭据，也不自动上传外网。

## 验证记录

Windows：Python 3.11.11、aiohttp 3.13.5。测试只使用本机随机端口 mock HTTP 和合成附件/凭据，未调用真实目标。

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe -W error::ResourceWarning -m unittest discover -s tests/unit -q
D:\software\conda\envs\llamafactory\python.exe -m ruff check src tests
# 对本批变更 Python 文件运行 ruff format --check
D:\software\conda\envs\llamafactory\python.exe -m pip wheel --no-deps --no-build-isolation --wheel-dir dist .
git diff --check
```

- 全量 226 项 unittest 通过（包含本机 HTTP 集成），ResourceWarning 作为错误；本轮最终运行耗时 16.735 秒。
- Ruff 检查 src/tests 通过；本批 18 个 Python 文件格式检查通过；git diff --check 通过。
- 无新增依赖的 wheel 构建通过：ai_perf-0.1.0-py3-none-any.whl，SHA-256 为 64c76676b849b7e3ce85b2b42d92432f8746a99123540f0d55e108e95dc394b8。
- 将最终 wheel 无依赖安装到隔离目录，确认实际从该目录导入。以并发 4 完成 100 个用例、200 次本机 HTTP 请求，导出包含 100 条逻辑记录、100 个 attempts、200 个 steps、409 个文件的完整采集包。
- 关闭 mock HTTP 服务并删除原始工作区后，在包含中文和空格的目录中执行独立 CLI 校验成功，无需原始运行目录或凭据。
- 用本机另一个工具环境的 JSON Schema Draft 2020-12 校验器检查四份 Schema，并验证实际导出的 1 份 manifest、100 条 records、100 条 attempts、200 条 steps，全部通过；未把该工具加入运行依赖。
- 新增/扩展回归覆盖并发配额、恢复计数/配额变更拒绝、部分产物、长重试中断、缺失与损坏包、只读崩溃导出、哈希与语义篡改、路径/链接/压缩风险、CLI 和实际性能准备阶段报告。

Linux：本机检测到 Docker CLI，但 Docker Desktop Linux 引擎未运行，只有 docker-desktop WSL 发行版；本批未在 Linux/容器中运行测试，也未交付 Worker 镜像。不能把 Python 代码可导入当作 Linux 验收。

## 后续与已知限制

- Windows Web/API 与任务包 1.2 CLI/页面导出已交付。结果包/导入与幂等、Linux Worker 按当前决定延期二期；严格断网独立机器、GUI 全旅程及真实业务协议仍须单独验收。
- 尚无跨 Run 合并导出、全盘容量/保留策略/自动清理、全局附件元数据生命周期。
- 快照/源用例与文件目录索引仍载入内存；附件流式读写，但包大小/记录数量应按部署资源配置，不宣称无限规模。
- 采集包只输出采集器实际取得的字节。SSE/Token 指标能力已在执行与报告层实现；业务特定的异步轮询、输出 URL 下载和动态认证仍须按真实接口契约适配。
- 哈希提供内容完整性，不提供发送者签名/身份认证；独立校验不会信任或执行快照中的目标配置。
- 本批没有新增运行时依赖；Schema 对照工具仅用于本机验证，运行时使用等价校验逻辑。

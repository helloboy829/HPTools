# Codex 启动提示词（可直接复制）

请先完整阅读仓库根目录 `README.md`、`AGENTS.md`、`docs/AGENTS.md` 和 `docs/` 下全部 Markdown 文档，包括 `docs/12_EFFECT_AND_PERFORMANCE_WORKFLOW.md`。2026-12-05 用户已明确批量效果输入输出采集、同数据集循环性能测试及按次数/时长停止；这些要求优先于历史计划。真实项目样例不代表统一模板；工程建议与未知项仍须明确标注。

当前最终架构已经确定：
- Windows 是唯一 Web 管理端，Python 3.11 + Conda + FastAPI，Vue3 编译静态资源由 FastAPI 托管。
- Windows 同时支持本机压测。
- Linux 只运行 Docker Worker，不部署 Web 管理端。
- Linux 和 Windows 不假设网络互通；第一期通过堡垒机人工 SSH/SFTP 双向传输标准任务 ZIP 和结果 ZIP。
- 两端共用同一套 Python 核心压测引擎。
- Linux 任务开始后不依赖 Windows 在线。
- 第一阶段最大并发 100。
- 必须支持 JSON、multipart 图片、PDF、Excel、多文件、Dify 文件上传后调用工作流等场景。
- 不得执行导入 cURL 中的 Shell 命令；不得把密钥明文写入任务包、日志和报告。
- Vue 在外网构建，内网仅运行 Python 和浏览器；静态依赖全部离线携带，无 CDN/npm/公网下载。
- 效果模式逐条采集脱敏业务输入输出并导出供外网评估；不要求首期内置语义评估。
- 性能模式复用相同 DatasetVersion，在固定并发下按请求数或持续时间二选一停止。
- blocking 响应不冒称可测 TTFT；token 计数需记录可信 usage/离线 tokenizer 来源。
- 阅读 `docs/13_REQUEST_IMPORT_AND_WORKFLOWS.md`：通用 cURL 导入不能只匹配示例；上传 → 提取 ID → 绑定后续请求是必需多步场景。每事务上下文隔离，明确端到端/仅业务调用测量范围；本地工作流执行器与 CLI 已实现，混合文档导入/推荐界面仍待开发。
- 阅读 `docs/14_MODE_POLICIES_AND_RECOVERY.md`：效果支持有界重试、断点续跑与失败重跑，性能强制单次尝试且不评答案内容；默认完整链路，用户可调仅业务调用。本地协调器已支持这些策略，次数/间隔由配置显式指定，不宣称产品默认值已冻结。旧 1.1 协议不足以表达新策略；1.3 仅为已实现的效果采集交换格式。范围和验证见 `docs/development/capture-report-delivery.md`。

第一步不要直接写代码。请先输出：
1. 逐文档阅读确认清单；
2. 需求理解和架构复述；
3. 关键模块依赖关系；
4. 数据库 ER 设计；
5. 任务包/结果包 JSON Schema 草案；
6. 项目目录树；
7. 每个里程碑的可交付内容与测试；
8. 文档中仍需确认的问题。

然后按 `docs/09_ROADMAP_AND_ACCEPTANCE.md` 的 M0 范围整理问题清单和交付物；涉及“待确认”的架构、数据安全或协议兼容决策时先等待确认。只可在已明确的范围内准备可审阅的基础方案，不得擅自改成 Linux Web 中心架构，不得引入 Redis/Ray/Celery 作为第一期必需组件。

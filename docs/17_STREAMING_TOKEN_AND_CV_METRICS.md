# 流式 AI、Tokenizer 估算与 CV 指标设计

## 1. 目标和已确认口径

本设计在现有 HTTP 执行上增加 SSE/流式协议观测、TTFT/Token 指标以及本地 Tokenizer 计数与估算；覆盖常见国产开源模型、自训练模型和 CV 模型。服务运行必须离线；Tokenizer 文件/模型处理器作为离线资产，不在运行中访问公网。

用户已确认：常见模型应按匹配的本地 tokenizer 自动计数；自训练模型通常无法取得 tokenizer 时，平台应合理估算 Token 数和吞吐；CV 也须覆盖。准确计数、估算及 CV 业务指标须明确区分，未知模型不因没有 tokenizer 而整个报告为空。

## 2. 指标来源层级

1. 服务端可信 usage（如口径和返回条件明确）优先；保存原始计数来源和覆盖率。
2. 本地模型专属 tokenizer：通过用户/发行包提供的受信任 tokenizer 资源注册 ModelProfile，记录家族、revision、文件哈希、预处理/Chat Template 和 special-token 计数约定。运行时只读本地文件。
3. 已知基座但没有专属资源：可选基座 tokenizer 估算，明确标记近似，不宣称等同训练模型。
4. 无法匹配任何 tokenizer：使用经合成语料评测并版本化的通用文本估算器，给出点估计及低/高参考范围；展示方法、版本、范围，不伪称精准计数。

所有计数须区分输入/输出、可见文本/隐藏特殊标记、是否包含 system/template 和流式/非流式来源。运行快照绑定 Profile、Estimator 版本和资源哈希，以便离线复现。禁止加载未经审核的模型仓库自定义可执行代码。

## 3. 流式协议与时间点

Transport 以有界异步读取消费完整响应，并把字节块交给协议适配器；SSE 解码正确处理 CR/LF、跨 chunk UTF-8、重复 data 行、注释/心跳、event/id、EOF 和断流。通用 SSE 解析不应假定业务字段；Model/Protocol Profile 配置生成内容事件、终止/错误事件、文本 JSON Pointer、usage 提取路径。

- TTFB：首个响应体字节。
- TTFT：首个非空、被 Profile 认定为生成内容的事件时间减请求开始；心跳和 role/start 元数据不触发。
- 输出 Token 数：服务 usage 或完成后对拼接可见输出用选中 tokenizer/估算器计数。
- Token/s：明确选取生成时间窗或完整请求时间窗，并报告来源与计数覆盖率；两种口径不能混称。
- 逐 Token ITL 只有协议明确逐 Token 事件或可信逐 Token 时间戳时才是实测。若仅有多 Token SSE 块，只可报告块级内容间隔/平均估算 TPOT，并标记估算，不得冒称真实 ITL。
- 不完整流、超限或无终止事件应记录 protocol incomplete，不将缓存耗尽时间当正常完成耗时。

## 4. CV/多模态

纯 CV 默认报告 requests/images/frames per second、每张/帧延迟、尺寸/像素量、输入/输出字节量及成功/错误事实；若接口有多个图像/帧，逻辑事务和图片/帧计数分别统计。没有模型视觉预处理配置时不虚构“视觉 Token”。VLM 的文本 Token 与图像/视频输入量分开；只有匹配预处理器/patch/crop 配置时才可额外报告视觉 Token，且另标来源。

## 5. 模块与验收

新增受限 `protocols/sse.py`、Tokenizer/Profile 与估算模块、指标聚合模型；Transport 暴露流式 chunk/时间观察接口，不依赖 FastAPI。Coordinator 在性能模式不缓存正文，但消费完整流并持久化轻量事件/指标；效果模式按采集策略保存完整可用输入输出并留标志。Web 报告显示实测/本地计数/近似/不可测状态。

合成验收覆盖 chunk 边界、UTF-8、心跳、断流、错误事件、终止事件、大小限制、无 usage、profile 缺失、标记资源校验、Tokenizer 与 fallback 估算的来源/范围、CV 图像/帧吞吐。测试不下载真实模型、不调用公网或内网目标。

Tokenizer 资源来源、许可证、体积/支持矩阵、校准语料/误差标准、常见 API 字段和 CV 代表接口尚待业务确认；没有这些实物时只能交付可配置能力、合成语料验证和有标记通用估算，不能宣称覆盖所有具体模型。

## 6. 本地 Tokenizer 注册与执行接线（2026-12-09）

Windows 工作区可在“模型资源”页登记用户/发行包提供的 `tokenizer.json`、模型别名、revision 和计数范围。资源内容仍放在 SHA-256 内容寻址 AssetStore 中，注册表仅保存引用与哈希；删除 Profile 不删除可能共享的资源。运行前核验资源大小/哈希，并在可选 `tokenizers` 运行库可用时预解析文件；性能执行按 `model_id` 规范化别名自动选择，本地计数和估算结果进入步骤事实，Run 快照记录 Profile 元数据、资源哈希和通用估算器版本。

服务端 usage 仍优先；缺库或未命中别名时继续使用标记的通用估算。Tokenizer 依赖为可选项，离线部署须准备对应平台 wheel；应用不自动下载，也不运行模型仓库自定义代码。项目未内置 Qwen/DeepSeek/GLM 的词表或作准确率/许可验收；CV 视觉 Token 仍须专用预处理器，不能从文本 tokenizer 推算。
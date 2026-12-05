# Codex 首批实现：单次 HTTP 与受控响应产物

## 目标和边界

基于 `dcb8a61` 与 12–15 规格，在 `transport/` 实现 RequestStep 单次 HTTP；`persistence/` 实现显式启用的响应产物流，不进入 CC 的 workflows 目录。先保证阻塞 HTTP 和真实附件链路、完整响应消费与安全失败，再由后续适配器连接 CC 的 SendStep；不将本批宣称为完整效果平台。

依赖：`transport → requests/assets/errors`，不导入 engine/FastAPI/workflows。`persistence` 接收已受控的流，不负责调度或答案评估。所有外部路径、上限、目标授权和超时显式提供；不虚构业务默认容量。

模型：TargetPolicy 固定已确认 origin；TransportLimits 区分缓存上限和完整响应上限；HttpResponseFacts 提供有界正文、完整性、字节数、单调时间。Multipart 文件只接受本次任务白名单中的 Asset ID。ResponseArtifact 由受控产物目录生成，不使用用户文件名。

## 实施阶段

1. 目标/请求校验与单次 HTTP：JSON/form/text/binary/none，重复项，显式秘密引用替换；禁止重定向、系统代理、Cookie 跨请求积累和底层重试。
2. multipart 文件与响应流：受管理 Asset 验证/流读取、响应缓存有界但消费到 EOF、硬超限失败，超时/取消可靠回收。
3. 可选响应产物：流式写入，已注入秘密的字节跨块脱敏，大小/哈希/完整性，失败和取消标记不完整；产物不等于检查点或完整业务采集包。
4. 本地 mock HTTP 集成、安全/无重试/资源测试，静态检查，交付说明与独立提交。

## 风险与保留事项

- aiohttp 自带对幂等请求的连接重试；必须在锁定版本适配中明确关闭并测试，不能只不写 retry 循环。
- 目标 origin 白名单是显式目标授权基础，复杂 DNS 网段/重绑定规则待部署配置；不扫描网络。
- 传输收到 EOF 不保证 SSE 业务协议正常结束；本批不伪造 TTFT/ITL，协议适配后续单独实现。
- 业务正文可能包含调用方未提供的秘密；产物字节脱敏保护已知秘密，不能宣称自动识别所有业务敏感字段。正式导出还需字段/产物策略。
- 核心轮子可跨平台，aiohttp 等二进制依赖需按平台离线构建；本次实际验证 Windows，Linux 不能仅凭代码宣称验收。
- 完整输入输出记录、配额/索引、效果重试/检查点/Run 恢复后续在 application/persistence 服务实现，本批不引入空实现或通过 mock 冒充它们。

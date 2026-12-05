# 上传文件后调用接口：设计示例

全部地址、文件内容和 ID 均为虚构。用于展示两条 cURL 的关联，不是现有执行器可运行的配置。

1. `upload.curl` 通过 multipart 上传文件，`upload.response.example.json` 展示一种可能的返回。
2. 将上传响应 `/id` 提取为当前事务的 `upload.file_id`。
3. `run.curl` 中的 `{{steps.upload.file_id}}` 表示待实现的步骤绑定：替换到 `/inputs/document/upload_file_id`，不可把占位字符串直接发给真实接口。
4. 将 `cases.jsonl` 的 `/values/question` 替换到业务 body `/inputs/question`，文件由该用例的 input_paths 关联到受管理 Asset。cURL 中的本机路径只作提示。

这些目标字段演示一种 Dify 风格的文件对象，不能当作所有 Dify 版本或所有组件的统一格式。实际 ID、文件对象与 user 等字段由接口说明/响应样例核对。

效果运行保留上传、调用两步的事实和最终业务输出。性能需要明确每次上传的端到端范围，或者先准备文件、只测试业务调用的范围，不能混用。详见[工作流规格](../../../docs/13_REQUEST_IMPORT_AND_WORKFLOWS.md)。

范围默认完整链路，用户可切换仅业务调用。效果允许有界重试和按有效上传结果恢复，性能每个计划步骤最多一次、不评答案内容；ID 过期和不确定提交不能直接复用，详见[模式策略](../../../docs/14_MODE_POLICIES_AND_RECOVERY.md)。这些执行能力尚未实现。

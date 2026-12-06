# 04 数据集、文件和请求构建

## 1. 范围与原则

本规格定义从可执行测试用例到真实 HTTP 请求的映射。首期要区分两种“文件格式”：一是作为用例输入的数据源（CSV/JSON/JSONL/XLSX 的正式支持清单仍待确认）；二是被测 API 要接收的真实附件（图片、PDF、Excel 等，按请求场景上传原文件）。把 `.xlsx` 当 API 附件支持，不自动意味着必须把任意 XLSX 工作簿解析成用例；支持 CSV 用例也不意味着可以把 PDF 附件抽取文本来替代原文件。对上传文件的压力测试必须实际上传原文件；只有用户明确选择“预处理文本模式”时才可用预处理后的文本替代原始文件。

具体格式支持级别若标为“建议基线”，实施前应结合源工作簿和样例确认。数据文件不得执行宏、公式、脚本或 Shell 命令。

2026-12-05 已明确批量效果采集与性能复用：首版数据入口采用已有 CSV/JSON/JSONL，推荐 JSONL；相对目录、数据/附件 ZIP、页面预览/绑定与导出规范见 [12 工作流](12_EFFECT_AND_PERFORMANCE_WORKFLOW.md) 和[脱敏示例](../examples/offline-ai-components/README.md)。XLSX 用例导入继续待确认。100 条用例用于效果遍历一次，也可用于性能按量/时长循环，不需复制三份来运行 300 次。

## 2. 数据集对象和版本

建议数据集由逻辑对象、不可变版本、可执行用例、预期结果、来源记录和附件组成。组件登记清单（含组件名称、接口信息和验收来源）是另一类导入对象，不直接当作可执行数据集：

```text
Dataset(id, name, source_format)
  └── DatasetVersion(id, version, source_sha256, schema, created_at)
        ├── TestCase(case_id, ordinal, values, payload?, expected?, provenance)
        └── Asset(asset_id, safe_name, size, media_type, sha256, storage_ref)

ComponentRegistrySource(id, source_sha256, source_format, mapping_version)
  └── ComponentProfile / ScenarioProfile 草稿（审核后才可执行）
```

`TestCase` 是一条待执行的业务样本，不是已渲染的 HTTP 请求。建议字段包括：稳定 `case_id`、有序 `ordinal`、保留 JSON 原生类型的 `values`、可选完整 `payload`、可选异构 `expected`、Asset 引用及来源/清洗记录。`payload` 可以为空，由已审核的 Scenario 映射构造；不得从字段名猜测请求含义。`expected` 由显式 evaluator/schema 解释，不能假定所有组件都返回同一形状。附件通过 Asset ID 引用，不能在用例中保存绝对路径。

若产品支持组件清单导入，应将其用于登记组件、功能层级、接口示例、验收来源和附件说明；其工作表、表头行、列映射和清单版本必须在预览时由用户确认。导入先生成未启用草稿，不自动执行网络请求。正式清单导入是否进入首版仍待确认，也可以先由用户手工维护 ComponentProfile。

创建 Run 时固定 `dataset_version_id`、用例 ID 与顺序、附件哈希以及 Request/Scenario/Evaluation Profile 版本。更新源文件或清洗规则应生成新 DatasetVersion，不覆盖已被历史 Run 引用的内容。

### 2.1 建议首期输入格式

| 格式 | 建议支持方式 | 注意事项 |
|---|---|---|
| CSV | UTF-8/UTF-8 BOM；首行字段名需经预览确认 | 分隔符和引号按 RFC 4180 兼容规则；其他编码要明确导入选项 |
| JSON | 根节点数组或定义明确的行数组 | 不允许任意对象展开造成歧义；对象型字典须选择显式路径/映射 |
| JSONL | 每行一个 JSON 对象 | 错误报告包含行号和字段路径；大文件逐行读取 |
| XLSX | 仅在格式清单获批后作为数据源；用户指定 sheet、标题行和数据范围 | 公式缓存值、合并单元格、隐藏行、多 sheet 行为待确认；禁止执行宏 |
| 附件目录 | CSV/JSON 行通过相对路径引用 | 限定在数据集根目录，禁止路径穿越和符号链接逃逸 |

CSV/JSON/JSONL 延用现有 Reader 作为首版数据入口；XLSX 仍是候选。必须区分“解析 XLSX 用例工作簿”和“把 XLSX 文件作为 HTTP 附件上传”。不假设单一清单表头，见 `10_SOURCE_WORKBOOK_NOTES.md` 和 `11_REAL_PROJECT_PATTERN_ANALYSIS.md`。页面目录/ZIP 导入与数据集持久化尚未实现。

### 2.2 数据行字段语义

建议把每条用例的输入值视为 JSON object；字符串、数字、布尔、null 和数组/对象均保留类型。字段名区分大小写。空白字符串与 null 不自动等价。输入缺字段、额外字段、类型不匹配时明确报出。`expected` 可为空，不阻止效果采集；只有实际评估时才需要明确规则和版本。未评估不能推定通过。

附件字段可以使用资产引用对象，而不是把文件二进制塞入 JSON：

```json
{
  "case_id": "case-001",
  "values": {"prompt": "总结此文件"},
  "asset_refs": [
    {"asset_id": "asset-uuid", "field": "document", "role": "input"}
  ],
  "expected": null,
  "provenance": {"source_file": "cases.jsonl", "source_line": 1}
}
```

### 2.3 当前 Reader v1 实现边界

`aiperf.datasets` 当前提供独立的可执行用例读取器和有限样本预览，技术实现支持 CSV、JSON 数组和 JSONL；它只负责把源记录转换为有序 `DatasetCase`、给出导入诊断并报告样本事实，不负责组件清单导入、Asset 落盘/去重、字段映射界面、请求构建、执行或效果评估。XLSX/XLS 用例工作簿解析仍待确认，不因 Excel 可作为 HTTP 附件而默认启用。

- 调用方必须显式传入绝对源路径和 `DatasetFormat`；附件校验时还要显式传绝对 `dataset_root`。
- CSV 使用 UTF-8/UTF-8 BOM 和首行表头。`case_id`、`component_id`、`scenario_id`、`payload`、`expected`、`source`、`metadata`、`asset_refs` 和 `input_paths` 列映射到同名用例字段；其它列（包括名为 `values` 的列）保持为 `values` 中的字符串。字段名为空或重复、数据行列数不匹配均会报错。单元格保持原始字符串，`001`、`false`、空单元格及看起来像 JSON 的文本不会被自动转型或反序列化。
- JSON 输入必须是对象数组；JSONL 每个非空物理行必须是一个对象。JSON/JSONL 中字符串、数字、布尔、null、数组和对象保留 JSON 类型；重复对象键、非标准 `NaN`/`Infinity` 常量及转换为非有限浮点数的溢出数值会拒绝。字符串内序列化的 JSON 不会二次解析。
- 对象可以使用显式 `values` 对象；未放入 `values` 的业务字段会并入 `values`。`case_id`、`component_id`、`scenario_id`、`payload`、`expected`、`source`、`metadata`、`asset_refs` 和 `input_paths` 会作为独立用例字段保留。CSV 的 `provenance` 列和 JSON/JSONL 的 `provenance` 字段均保留在 `provenance.source_metadata`，读取器同时写入源文件名和物理记录起始行。
- 缺少 `case_id`、JSON null ID 或 CSV 空 ID 时，读取器按源顺序生成 `row-000001` 等 ID；显式重复 ID、JSON 空白 ID 会给出可定位错误。重复 ID 检测需要在导入期间保存已见 ID 集合，因此额外内存随用例数量增加；正文记录仍逐条产出。
- 空 CSV/JSONL 行默认报错；只有显式设置 `DatasetReaderOptions(skip_blank_rows=True)` 才跳过。跳过空行不增加用例 ordinal。错误详情只含源文件名、行号、字段和固定原因，不回显数据值或附件路径。
- `input_paths`、结构化 JSON/JSONL 的 `asset_refs[*].path` 和 `DatasetReaderOptions.attachment_fields` 指定的字段只用于路径安全检查；值保持原样，不会因此自动转成 Asset。null、空字符串和空数组表示没有本地路径；非空路径必须是数据集根目录下存在的普通文件；拒绝绝对路径、盘符/UNC 路径、`..` 穿越、缺失文件和解析到根目录之外的符号链接。已管理的 `asset_id` 不当成本地路径处理。CSV 的单元格一律作为字符串保留，不会把其中的 JSON 文本解析成 `asset_refs` 对象。

### 2.4 有限样本预览

`preview_dataset(source, format, sample_limit=N, ...)` 只读取前 N 条有效记录，并最多再读取一条记录来判断 `has_more`。这条 lookahead 记录必须经过与正式读取相同的格式、重复 ID、空行和附件路径校验，但不计入样本或字段统计；如果它有错误，预览会返回安全的 `DatasetImportError`。预览结束会关闭源文件，不保留打开的句柄。

预览返回 `DatasetPreview`：

- `sampled_cases` 按源顺序保存最多 N 个 `DatasetCase`；
- `has_more` 表示是否成功读到第 N+1 条；
- `fields` 按 CSV 表头或 JSON 记录首次出现顺序保存顶层 `DatasetFieldObservation`；
- `total_count` 和 `source_sha256` 固定为 `None`，因此预览不等价于完整 DatasetVersion 校验。

字段观察来自原始源记录，不从规范化后的 `DatasetCase` 反推。`present_count` 只统计实际出现的字段，`null_count` 只统计显式 JSON null；缺字段不计为 null。类型只报告样本中观察到的 `string`、`number`、`boolean`、`null`、`object` 或 `array`，按首次观察顺序去重；布尔值不视为数字。CSV 表头字段即使没有数据行也会出现在预览中，CSV 单元格始终报告为字符串，空字符串不会自动变成 null。

预览可以验证声明的相对附件路径，但不会打开或读取附件内容，也不会自动创建 Asset。预览只适合确认样本结构和显式映射前的事实，不能据有限样本推断全文件 schema、必填性或业务字段语义。字段映射仍须由调用方提供明确的源路径和目标字段规则；禁止根据列名相似度或字符串内容自动猜测请求含义。

### 2.5 显式字段映射

`DatasetMapping` 按调用方给出的 JSON Pointer 把源记录投影为 `DatasetCase`，不根据列名或内容推断语义：

```python
from aiperf.datasets import DatasetFieldMapping, DatasetFormat, DatasetMapping

mapping = DatasetMapping(
    source_format=DatasetFormat.JSONL,
    fields=(
        DatasetFieldMapping("/case_id", "/case_id"),
        DatasetFieldMapping("/row/text", "/values/prompt"),
        DatasetFieldMapping("/row/extra", "/values/extra", required=False),
    ),
)
```

- `source_pointer` / `target_pointer` 使用 RFC 6901 JSON Pointer；`target_pointer` 只能指向用例元数据字段（`case_id`、`component_id`、`scenario_id`、`payload`、`expected`、`source`、`metadata`、`asset_refs`、`input_paths`）或 `values/<key>`。
- `required=True` 时源字段缺失报错；显式 JSON null 属于"存在"的值，会原样保留。可选字段缺失时不写入 `values`。
- `unmapped_policy` 默认 `REJECT`：任何未映射的源叶子字段都会报错；设为 `IGNORE` 时丢弃未映射字段。映射结果不会自动合并未映射字段。
- CSV 映射只允许字面表头列（单段 Pointer），不会解析单元格内的 JSON 文本；数组索引必须是 ASCII 规范整数（`0`、`1`…，不接受 `01`、`-1`）。
- 映射后的 `case_id` 必须是非空字符串，不会像未映射读取那样自动生成行 ID。
- 映射错误 `DatasetMappingError` 定位到源文件、行、字段和目标，不回显数据值。
- 预览在映射模式下额外报告样本内的未映射叶子路径 `unmapped_fields`。
- 当前只有内存映射模型：映射版本的持久化、界面和 DatasetVersion 关联仍未实现。

`DatasetCase` 是 frozen dataclass，可防止字段重绑定；其中用于保留原生 JSON 类型的 dict/list 是普通 Python 容器，仍可被调用方修改。创建 DatasetVersion/Run 快照时，后续服务必须进行独立序列化或复制，不能把该读取对象本身当作深度不可变快照。

CSV 和 JSONL 按行读取，JSON 数组按记录增量解码。每条记录及单个字段仍需驻留内存；格式总大小、单记录大小、总附件大小和保留期还没有业务批准值，需在后续导入/资产服务中单独配置和验收。读取器不计算完整 DatasetVersion 哈希；创建不可变版本和资产哈希属于后续服务层。

用例读取使用共享 Engine 包中的纯 Python 接口：

```python
from pathlib import Path

from aiperf.datasets import (
    DatasetFormat,
    DatasetReaderOptions,
    iter_dataset_cases,
    preview_dataset,
)

preview = preview_dataset(
    Path(r"D:\datasets\cases.jsonl"),
    DatasetFormat.JSONL,
    sample_limit=50,
    dataset_root=Path(r"D:\datasets"),
    options=DatasetReaderOptions(attachment_fields=("document_path",)),
)
for field in preview.fields:
    print(field.path, field.observed_types, field.present_count, field.null_count)

for case in iter_dataset_cases(
    Path(r"D:\datasets\cases.jsonl"),
    DatasetFormat.JSONL,
    dataset_root=Path(r"D:\datasets"),
    options=DatasetReaderOptions(attachment_fields=("document_path",)),
):
    print(case.ordinal, case.case_id, case.values)
```

以上目录、样本上限和字段仅作 API 用法示意，不是产品默认值或固定业务 schema。`sample_limit` 必须是大于零的整数；预览限制的是保留和统计的样本数，且只额外消费一条记录用于 lookahead。

## 3. 文件管理与安全

- 上传按流处理；服务端设置可配置的单文件、总量和文件数量限制（具体数值待确认）。
- 原始文件名仅作展示元数据；落盘名使用随机 ID 或内容哈希，不能直接拼接用户文件名。
- 保存大小、SHA-256、识别的媒体类型和导入来源；客户端声明的 MIME 类型不能单独作为真实性依据。
- 文件引用必须解析到应用控制的存储根目录；拒绝 `..`、绝对路径、UNC 路径、盘符路径、符号链接越界。
- 预览只处理允许的格式和有限范围，不执行 Excel 宏、嵌入对象、脚本或外链。
- 任务包导出时只包含该任务实际引用的附件；重复附件可按 SHA-256 去重，但引用关系需保留。
- 文件读取使用流或受限缓存；不因并发数等于 100 就把 100 份大文件全部复制到内存。

### 3.1 当前 AssetStore 基础能力

`aiperf.assets.AssetStore` 提供底层文件对象存储，不等于完整 Asset 管理服务或 DatasetVersion。调用方把已打开的二进制流传入 `store()`，必须逐次提供非负整数 `max_bytes`；设为 0 时只接受空文件：

```python
from pathlib import Path

from aiperf.assets import AssetStore
from aiperf.config import AppPaths

store = AssetStore(AppPaths.from_root(Path(r"D:\aiperf-data")).assets)
with Path(r"D:\datasets\image.png").open("rb") as source:
    asset = store.store(source, filename="image.png", max_bytes=20 * 1024 * 1024)

store.verify(asset)
with store.open(asset, verify_integrity=False) as source:
    first_chunk = source.read(64 * 1024)
```

示例中的根目录和 20 MiB 限值只是调用示意，不是平台默认值。`store()` 不拥有调用方的源文件句柄；它按固定大小块流式读入 `.staging`，同步计算字节数和 SHA-256。超限或读取失败会清理暂存文件并返回安全错误；校验成功后以内容哈希作为对象 ID，存到 `sha256/<前两位>/<完整哈希>`。同内容并发写入通过原子 no-clobber 提交共用一个对象；发现已有对象时重新验证其内容，不覆盖损坏对象。临时文件与对象目录位于同一资产根下，避免跨卷提交。

`AssetRecord` 包含哈希 ID、大小、清理后的展示名和相对 `storage_ref`，由 `store()` 返回；当前没有持久化元数据索引、来源/版本关联、媒体类型检测或引用计数。展示文件名只保留 basename 并过滤路径分隔符、控制字符和平台禁用字符，不参与存储路径构造。`open()` 默认完整校验 SHA-256 后将句柄复位到文件开头；压测前应先对运行需要的资产调用 `verify()`，执行热路径可在明确完成该预检后使用 `open(..., verify_integrity=False)`，只做存储路径与大小检查，避免每个请求都重复扫描大文件。对象写入后应被视为不可变；文件系统或管理员可能造成的外部篡改由 `verify()` 检出。

原子提交优先使用同一文件系统内的硬链接。若 Windows 文件系统不支持该方式，会回退到 Windows 的原子改名语义；Linux/其它 POSIX 文件系统需支持硬链接，否则写入会安全失败。当前只在本机 Windows 验证。总容量、文件数量、MIME 嗅探、持久化元数据/来源、Asset 与 DatasetVersion 的关联、引用生命周期、删除和暂存区恢复策略仍未实现或待确认；这里的 `max_bytes` 只约束一次写入，不是全局配额。

## 4. 请求定义

建议一个 RequestSpec 可以是单个 HTTP 请求，也可以由有序 Step 列表组成。

### 4.1 单请求字段

| 字段 | 说明 |
|---|---|
| `method` | 标准 HTTP 方法；不支持或危险方法需显式策略 |
| `url` | 相对路径或完整 URL；目标基址由 API 环境/任务明确配置 |
| `query` | 有序键值项；支持模板变量 |
| `headers` | 键值项；凭据字段只能用安全引用，不允许秘密常量被导出 |
| `body.kind` | `none`、`json`、`form`、`multipart`、`text`、`binary` |
| `timeout` | 可覆盖默认值的有界时限 |
| `redirect_policy` | 建议首期默认不跟随跨主机重定向 |
| `response_rules` | HTTP 和业务校验配置 |

请求头应允许重复键的行为需确认；敏感头默认标记并脱敏显示。

### 4.2 多步流程

Step 按稳定 `step_id` 和顺序执行。每一步可读取数据集变量和此前步骤输出。建议首期只支持串行步骤，不支持并行分支、条件循环或任意脚本。前一步失败时是否停止后续步骤应由流程策略明确，默认建议 fail-fast。

每一步结果保留请求耗时、HTTP 状态、传输错误、规则结果和被允许的字段提取结果。事务总结果由步骤策略聚合，不用最后一步的 HTTP 200 简单替代。

## 5. 变量插值与凭据

批量请求采用显式 RequestBinding，将用例源 Pointer 绑定到 body/query/header/part 的目标位置；它与 Reader 的字段映射不同。一个源可绑定多个目标，例如 question 同时替换 `/query` 和 `/inputs/userinput.query`。整值替换保留原生类型，含点的属性名按字面处理；字符串形式的 weather/holidays/prediction_json 不自动二次解析。详细建议见 [12 工作流](12_EFFECT_AND_PERFORMANCE_WORKFLOW.md)。本地绑定执行器已支持显式 StepBinding，配置见[本地示例](../examples/local-execution/README.md)；下列 dataset/steps 模板字符串仍是建议语法，不能替代现有绑定字段。

建议变量语法：

- `{{dataset.field_name}}`：当前数据行字段。
- `{{steps.upload.output#/data/id}}`：之前步骤 JSON Pointer 路径的提取值。
- `{{secrets.API_TOKEN}}`：执行端秘密提供器提供的值。

以上语法属于建议基线，正式冻结前须确认转义和嵌套规则。缺失变量应在运行前或构建请求时失败并产生明确错误，不能悄悄替换为空字符串。

秘密值只能在发送阶段注入内存，不应复制到任务快照、错误文本、WebSocket、日志、导出包或普通报告。Windows 和 Linux 各自独立配置同名 secret ID；任务包只保留 ID 和必需性标记。

## 6. multipart 和多文件

每个 multipart part 建议具备：

```json
{
  "name": "files",
  "kind": "file",
  "source": {"dataset_field": "document"},
  "filename_mode": "asset_name",
  "media_type_mode": "detected"
}
```

文本 part 可配置固定值或变量。相同 `name` 多次出现应保留为多个 part，不应被字典覆盖。实际请求使用随机 boundary，并由 HTTP 客户端正确编码。用户可以为每个 part 指定字段名、文件名策略和可选媒体类型覆盖；媒体类型不能改变原始文件内容。

需要分别验收：一个文件、同字段多文件、多字段不同文件、文本字段+文件、空附件、非 ASCII 文件名、大附件、附件丢失和附件哈希不匹配。

## 7. Dify 文件上传和工作流

用户已明确上传接口获取 ID、后续接口使用 ID 是必需场景。建议通过可配置的普通 HTTP Step 实现，不限定 Dify；下面是通用两步流程：

1. 使用文件上传端点发送真实附件并获取文件标识。
2. 把返回的文件标识和用户字段映射为后续工作流请求变量。
3. 调用工作流端点并传入文本、文件引用及其他数据集变量。
4. 对上传和工作流各自记录步骤结果，并按事务规则计算整体结果。

API 路径、认证头、文件类型、`user` 字段和返回 JSON 结构应由用户/API 配置决定，不硬编码为单一 Dify 版本。响应字段提取应支持有限、明确的 JSON Pointer 语义。不得在文档或测试中使用真实 Token。

新增的 [13 通用导入与工作流规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md) 定义推荐/确认、ResponseExtraction、StepBinding、每事务上下文、失败/跳过与上传测量范围。当前 WorkflowSpec/WorkflowRunner 已通过显式绑定与提取串联真实上传和业务调用，并隔离每事务上下文；推荐/确认界面尚未实现。

按最新要求，完整链路是多步性能默认值，用户可切换仅业务调用。效果允许有界重试和从有效检查点/失败项续跑，性能每个计划步骤最多一次；file_id 的有效期/复用与不确定提交按 [14 模式策略](14_MODE_POLICIES_AND_RECOVERY.md) 处理，不能跨用例串用或在性能失败后隐式补传。

## 8. cURL 导入

cURL 导入只是将命令文本解析为请求草稿，永不执行所导入命令。

目标是适配不同命令结构与显式支持矩阵，而非对示例做字符串替换。智能推荐可基于请求树、数据与响应样例提出字段/步骤关联，用户确认后保存复用；不能自动猜测哪个 ID 有业务意义。方言/便捷选项/文件参数的现状与建议覆盖见 [13 规格](13_REQUEST_IMPORT_AND_WORKFLOWS.md)，并非下表全部已实现。

- 不调用 shell、`cmd.exe`、PowerShell 或 `bash` 来解析。
- 拒绝或提示 `--config`、`--next`、`--proxy-command`、命令替换、管道、重定向和无法安全解释的扩展。
- 解析支持的 URL、方法、header、data、form/file 参数，展示解析结果并要求用户复核。
- cURL 中疑似 Token/密码的字段导入为秘密引用占位符或脱敏文本，不能默认为可导出普通请求字段。
- 不支持的选项逐项列出；不可静默忽略影响请求语义的参数。
- shell 转义语义复杂时，宁可拒绝导入并要求手动配置，不能执行原文求值。

首期解析器只接受以下参数，并将命令转换为单个 HTTP 请求草稿：

| 用途 | 支持写法 |
|---|---|
| 请求方法 | `-X METHOD`、`--request METHOD`、`--request=METHOD` |
| 请求头 | `-H 'Name: value'`、`--header 'Name: value'`、`--header='Name: value'`；重复头按原顺序保留 |
| URL | 第一个位置 URL，或 `--url URL` / `--url=URL`；仅接受 HTTP/HTTPS 绝对 URL |
| 请求体 | `-d`、`--data`、`--data-raw`、`--data-binary`；参数和值可分开，长参数也支持 `--data=value` 形式 |
| multipart | `-F`、`--form`，支持文本字段及 `name=@path` 文件字段 |
| 重定向意图 | `-L` / `--location`；只在导入诊断中保留意图，不自动启用重定向，需独立目标策略审核 |

支持引号外的反斜杠 LF/CRLF 续行；不调用 Shell 求值。编号、响应 JSON 与多条命令混合的整份说明文件仍不能直接作为单命令输入，需由后续文件导入界面分段供用户选择。真实样例不能作为仓库夹具；只使用脱敏示例测试。

当前 `CurlImportResult.redirect_requested` 表示 `-L/--location` 意图，并产生固定警告；它不是 RequestStep 的重定向执行开关。JSON/form Content-Type 的 `--data-binary` 也按声明类型解析并去除疑似凭据，未声明结构的 binary 仍是文本字节草稿；导入器不能识别任意自由文本中的全部秘密。

已知的 token 数量/预算字段（如 max_tokens、max_completion_tokens、prompt_tokens、completion_tokens）保留原值和类型，不误当认证 token；api_token/access_token 等认证字段仍转为秘密引用。

未指定方法时，无请求体默认为 GET，有 data/form 请求体默认为 POST。URL 查询参数和重复字段按顺序保留；多个 data 参数按 cURL 语义以 `&` 拼接。表单 Content-Type 将 data 解析为有序键值对，JSON Content-Type 将合法 JSON 解析为 JSON 值。无 Content-Type 的 data 按文本处理。每个 cURL 输入只允许一个 URL 和一个请求，不支持 `--next` 或隐式多请求。

导入器仅使用命令文本解析，不启动 Shell/子进程、不访问网络，也不打开本地文件。`-F 'name=@path'` 中的路径只作为导入提示保存，提示用户在执行前选择受管理的文件；导入阶段绝不会读取该路径。cURL 会自行读取文件的 `-d @path`、`--data @path`、`--data-binary @path`、`-F 'name=<path'` 和带 MIME 参数的 multipart 文件写法不在支持范围内，会被拒绝。敏感头、查询/表单字段以及 JSON 对象中名称疑似凭据的值替换为 `{{secrets.NAME}}` 引用，并在结果中列出需绑定的凭据名称。无法识别的参数、Shell 管道/重定向/命令替换和格式错误输入将安全拒绝，诊断不回显命令内容或值。

## 9. 业务规则和响应体处理

校验规则参见 `03_EXECUTION_ENGINE.md`。效果模式逐条流式保存去凭据后的业务输入/输出，供外网评估；提取答案不能替代原始业务响应。性能模式默认不保存正文，只受限缓存并完整消费响应，或明确记录超限失败。流式接口同时区分原始事件、最终输出与首生成内容时点。容量、保留期和允许带出字段仍需配置；截断/缺失不能静默当完整采集。

## 10. 校验阶段

1. 导入校验：文件格式、编码、sheet、列名、空行和类型。
2. 映射校验：RequestSpec 所需变量是否存在；变量类型是否可编码。
3. 文件校验：引用存在、大小/哈希匹配、位于存储根目录。
4. 导出校验：目标、数据集版本、附件和 Linux 凭据引用齐备。
5. 执行时校验：模板渲染完成、秘密可用、请求大小和超时符合限制。

错误应包含来源文件、行号、字段或 step ID，但不包含凭据值。

## 11. 待确认

1. XLSX/XLS 用例与组件清单是否导入、最大数据规模；CSV/JSON/JSONL 延用已有 Reader。
2. Excel 多 Sheet、公式单元格、合并单元格和隐藏行的处理规则。
3. 是否需要数组/嵌套对象的字段映射界面。
4. 插值语法、JSON Pointer 提取和失败时后续步骤策略。
5. 上传大小、附件数量、允许的文件后缀和 MIME 策略。
6. cURL 导入支持的确切选项集和格式版本。
7. 效果输入输出的容量、脱敏细则、允许带出字段和留存周期；效果采集/导出已明确纳入。

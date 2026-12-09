# Windows 源码安装与首次验证

本文面向从 GitHub 拉取 `main` 后，在 Windows 机器上启动 AI-PERF 页面进行验证。当前 GitHub 仓库交付的是**源码**，不是可双击安装的 Windows 安装程序；该流程适合开发/试用验收，不替代正式离线发行包验收。

## 1. 环境要求

### 必需

- Windows x64（本项目本批验证环境为 Windows x64；具体 Windows 版本尚未在干净机器矩阵中逐一认证）。
- Git，用于克隆仓库及更新代码。
- 64 位 Python 3.11。推荐安装 Python.org x64 版本并确认 `py -3.11 --version` 可用；若使用 Conda，先创建并激活 Python 3.11 环境，跳过 venv 创建命令，并把后续 `.venv\Scripts\python.exe` 替换成该环境的 `python`。仓库 Web 依赖锁文件为 `requirements/windows-py311-web.txt`；其他 Python 版本、32 位 Python 未验收。
- 能访问 GitHub 及配置的 Python/npm 包源，供首次依赖安装使用；如果机器不能访问包源，须事先准备经验证的离线 wheelhouse/npm 缓存，本仓库不包含这些二进制依赖。
- 可运行 JavaScript 的现代浏览器（Microsoft Edge 或 Google Chrome）。浏览器需在运行服务的同一台机器上访问本机回环地址。
- 工作区所在磁盘可写且空间足够。建议使用本机 NTFS 目录；UNC/网络共享目录的锁、权限和恢复行为尚未验收。

### 仅构建页面时需要

- Node.js **20.19.x** 或 **22.12.0 及以上 22.x/更高兼容版本**；Vite 8 的引擎要求为 `^20.19.0 || >=22.12.0`。本批使用 Node `v20.19.5`、npm `10.8.2` 验证。
- npm，用于按 `frontend/package-lock.json` 执行 `npm ci` 并构建 Vue 页面。Node/npm **只在源码构建时需要**，Python Web 服务运行时不需要 Node/npm。

### 可选

- 如要使用本地精确文本 tokenizer，需安装 `model-tokenizers` extra 并提供已审核的 tokenizer 资源；仓库不携带 Qwen/DeepSeek/GLM 等模型词表。未安装时仍可运行，计数按产品规则使用有标记的估算。
- CV 图片/视频工作量须由数据集显式提供；视觉 Token 和专用 CV/VLM 预处理器未交付。

## 2. 从 GitHub 获取源码

在 PowerShell 中运行：

```powershell
git clone https://github.com/helloboy829/HPTools.git
Set-Location HPTools
git switch main
git pull --ff-only origin main
git log -1 --oneline
```

请记录最后一条输出的提交号，便于回报验证结果。若已有克隆：

```powershell
Set-Location D:\code\HPTools
git switch main
git pull --ff-only origin main
```

## 3. 建立 Python 环境并构建 UI

以下命令均从仓库根目录执行。无需激活虚拟环境：

```powershell
py -3.11 -m venv .venv
& .\.venv\Scripts\python.exe -c "import struct,sys; assert sys.version_info[:2] == (3,11) and struct.calcsize('P') == 8; print(sys.version)"
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -e ".[web,web-test]"

Push-Location frontend
npm ci --ignore-scripts
npm run build
Pop-Location

Test-Path .\src\aiperf\web\dist\index.html
```

最后一条应显示 `True`。`src/aiperf/web/dist/` 是本机构建产物，刻意不提交到 Git；每个源码克隆都须先构建页面，否则服务会返回 `UI_NOT_BUILT`。`npm ci --ignore-scripts` 从锁文件安装前端依赖；若使用内网镜像，请确认该镜像包含锁定版本及当前 Windows x64 所需的 Vite/Rolldown 可选包。

需要运行 Python 全量测试时：

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
& .\.venv\Scripts\python.exe -W error::ResourceWarning -m unittest discover -s tests/unit -q
```

预期测试数量会随分支提交变化；请以实际失败/跳过数为准。测试所需 Web/HTTP 客户端 extras 已包含在上面的安装命令中。若本地没有 Vite，检查是否在 `frontend` 目录执行过 `npm ci --ignore-scripts`。

## 4. 启动本机 Web 服务

为应用数据建立独立目录（不要把运行数据写进源码目录）：

```powershell
New-Item -ItemType Directory -Force D:\AI-PERF\workspace | Out-Null
& .\.venv\Scripts\python.exe -m aiperf serve `
  --workspace D:\AI-PERF\workspace `
  --port 8765
```

默认只监听 `127.0.0.1`，不要通过 `0.0.0.0` 暴露到局域网。保持 PowerShell 窗口运行，在**同一台机器**的 Edge/Chrome 地址栏打开：

```text
http://127.0.0.1:8765/
```

健康检查可在另一个 PowerShell 窗口执行：

```powershell
Invoke-RestMethod http://127.0.0.1:8765/api/v1/health
```

应返回 `status: ok`。停止服务时回到服务窗口按 `Ctrl+C`。如果端口占用，改用 8766 等空闲端口，并在浏览器和健康检查命令中使用相同端口。

## 5. 首次使用与安全条件

1. 先只验证页面、请求编辑、数据集预览等**不发送目标请求**的流程。
2. 要启动正式请求前，必须由操作者确认目标 API 属于其有权测试的范围，并在页面显式确认授权。建议第一轮使用获批的低风险接口、小数据集和低并发。
3. `examples/local-execution/effect.json` 是文档示例：目标为 `.invalid`，且 `authorization_acknowledged` 为 `false`；它是不可直接执行的安全示例，不是可用测试账号/API。不要将真实凭据写入 JSON、命令行参数或 Git；只配置凭据环境变量。
4. 当前页面只在 `127.0.0.1` 提供服务。浏览器地址、Origin 和服务绑定必须一致；不要用机器名、局域网 IP 或反向代理替代本机地址，除非已专门配置并完成安全评审。
5. 运行目录保存 SQLite、效果采集输入/输出和资源附件。执行真实业务数据前，请先确认数据落盘位置、备份、访问权限和保留要求；当前没有全盘配额/自动清理策略。
6. 真实内网异步轮询、响应 URL 文件下载、动态认证、真实模型 tokenizer 许可/准确率，以及 GUI 全旅程和严格断网独立机器验收仍需按具体环境单独确认。

## 6. 快速排错

- `UI_NOT_BUILT`：回到仓库 `frontend/`，完成 `npm ci --ignore-scripts` 和 `npm run build`。
- `No module named aiperf`：确认从仓库根目录运行，且使用 `.venv\Scripts\python.exe`；`pip install -e ".[web,web-test]"` 应已成功。
- 浏览器无法连接：确认服务进程仍在运行、端口相同，并使用精确地址 `http://127.0.0.1:<端口>/`。
- 授权/目标错误：先在页面检查任务配置中的 `allowed_origins`、`base_url` 和授权确认；不要为绕过校验而关闭安全限制。
- 依赖安装失败：检查 Python 为 3.11 x64、Node 满足 Vite 版本要求、包源可用；在离线环境不要临时切公网，应使用经批准的离线依赖介质。

## 7. 交付边界

完成以上步骤，只能说明这台机器的**源码启动与本机页面冒烟验证**通过。它不能单独证明：干净 Windows 机器的正式安装升级/回滚、严格断网运行、组织供应链/SBOM/许可证审批、真实业务协议适配、Linux Worker、结果包/导入或跨平台执行。Linux Worker、结果包和结果导入当前列入二期。

# Project Atlas · 项目图谱 0.9.0

同一个项目有工作目录、旧版副本和散落的实验文件。**先把它们放进一棵逻辑项目树，再决定是否移动磁盘上的文件。**

Windows project catalog with file maps, reversible organization tasks and read-only MCP search. Chinese UI · Python 3.12 · PySide6 · SQLite · LangGraph

![项目图谱的文件地图，左侧是项目树，右侧是分块地图和对应文件列表](docs/file-map.png)

图中使用模拟的气象站项目。勾选「包含子项目」后，当前目录的 8 个文件和旧版的 2 个文件一起显示。取消勾选即可单独查看当前版本。

- **自己找文件**　从项目树进入文件地图，按名称、路径或摘要缩小范围。
- **让助手找文件**　先建本地索引，再用只读 MCP 搜索和核对路径。桌面窗口可以关闭。
- **整理旧版本**　先复核归属，再单独审核文件操作。调整逻辑层级不会移动原件。

这是 Astra 0.9.0 的公开源码版，沿用 Project Atlas 的应用名称、命令和 Windows 设置。扫描、检索、层级复核和旧版目录的本地检查都可以离线使用。

[0.9.0 整理与审核指南](RELEASE-0.9.0.md) · [会话线索的读取范围](docs/READERS.md)

## 快速开始

1. 在 Windows 10 或 11 安装 64 位 Python 3.12 和 Python Launcher。将源码放到可写目录。
2. 解压后双击 `setup.cmd` 安装依赖，然后双击 `start.cmd`。也可使用下方 PowerShell 命令。
3. 打开「工作区」，选择一个小型目录，点击「开始扫描」。所有预设来源默认关闭。扫描结果会自动保存，重启后可以继续浏览。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -B -X utf8 main.py
```

## 日常使用

- **项目树** · 拖动项目并确认新上级。逻辑归类不会移动磁盘文件。选择「拆出子目录」可单独管理嵌套项目。
- **文件地图** · 通过目录、类型或项目查看分块。扫描按路径、大小和修改时间复用摘录。改动未改变大小和时间时可能漏检。无需 Everything。
- **跨设备文件** · 将 `devices.example.json` 复制为 `devices.json`，只保留有权访问的目录。远端使用已配置的 SSH 别名，手动刷新时发送 Python 扫描程序。可设置 family 字段归组。离线查询使用缓存。
- **分析助手** · 可选本机兼容 OpenAI 的接口，默认 http://127.0.0.1:1234/v1 。环境变量为 ATLAS_MODEL_URL、ATLAS_MODEL。ATLAS_MODEL_KEY 仅发往本机端口 1234。端口转发可能将材料送往另一台机器。
- **任务对话** · 选定项目后，通用任务可以直接改名、移动、写入或打包普通文件。读正文、查索引、调整项目关系和隔离原件按次授权。请先在副本上试用。
- **运行产物** · 如需折叠某个项目的 `output` 目录，启动前将环境变量 `ATLAS_OUTPUT_PROJECT` 设为该项目根目录的绝对路径。只影响文件地图的显示。

## 整理旧项目

1. 在「任务对话」选择「回收站 · 旧目录」，指定整理范围和要保留的主项目，点击「本地检查」。
2. 在「审核与回退」核对候选路径、风险和排除原因。勾选需要回收的目录，再点「批准所选」。未批准的建议不会移动文件。
3. 已回收的目录保存在当前用户主目录下的 `Atlas回收站`，可按批次还原。请保留原安装目录内的 `archives` 和签名密钥。跨盘整理会先复制并校验，再移除原件。

「层级复核」用于调整索引里的项目关系，不移动磁盘文件。共享环境可以单独标记和保护。批量整理普通文件时，请先查看预览中的实际目标路径。

## 在软件中配置模型

1. 在「任务对话」或「分析助手」打开「配置模型」。选「＋ 新建配置」，填写配置名。OpenRouter 预设为 https://openrouter.ai/api/v1 和 qwen/qwen3.5-35b-a3b。也可选择智谱 GLM、DeepSeek 或本机 HTTP /v1 接口。每份配置可单独设置模型 ID、密钥、最大输出和温度。
2. 输入对应服务的 API Key，点击「保存并设为默认」。本机可留空。「测试并读取模型」只请求列表，不能证明模型有推理额度。可先不选项目，发送一句简单问候验证对话。
3. 继续新建其他配置，点「保存配置」。切到「按任务分配」，为通用任务、旧版本归集、批量整理、回收站、失败复核和各分析技能选择模型，再点「保存任务分配」。失败复核默认跟随通用任务，其余未指定项跟随默认。没有默认配置时使用分析助手手填值。
4. 云端任务在发送前会询问。OpenRouter 可能把内容交给下游推理商。单独指定云端复核会在任务启动前确认是否允许发送目标、失败回执和可用工具名。切换服务前请检查权限和材料。

配置默认保存在当前用户的 Windows 设置中。密钥单独写入 Windows 凭据管理器，按配置和接口隔离，不随项目档案导出。编辑时留空沿用原密钥，换地址请新建配置。删除配置会清除对应凭据。无需环境变量。手填模式可使用 `OPENROUTER_API_KEY`、`GLM_API_KEY` 或 `DEEPSEEK_API_KEY`。通用任务取消原先 15000 字符的 JSON 限制，响应体上限为 8 MiB，仍受模型输出额度和各工具限制。

## 本地数据和恢复

工作目录包含未加密的索引、文件路径、短摘录和报告。选择会话来源还会保存会话线索。不要公开运行后的完整目录。建议单独备份 archives、各 SQLite 数据库和恢复目录。

「审核与回退」分别记录项目关系和任务文件变更。原件可能保存在 .atlas-recovery 中。确认基线将锁定更早的操作。手动实体整理与旧版本归集有各自的恢复记录。发生版本冲突时停止并检查记录。回退不能代替独立备份。

## Codex 与 MCP

先完成一次本地扫描。可从项目目录执行以下命令注册可选的 stdio 服务。桌面应用无需常驻。

```powershell
codex mcp add atlas -- (Resolve-Path .\.venv\Scripts\python.exe).Path -B -X utf8 (Resolve-Path .\atlas_cli.py).Path mcp
.\atlas-query.cmd projects
.\atlas-query.cmd search README.md
```

将 integrations/atlas-find 复制到用户目录的 .agents/skills 下可启用检索提示。工具包括 projects、overview、search、verify、relations 和 search_devices。索引变更后下次调用刷新缓存。verify 仅检查索引中的本机文件元数据。MCP 不执行改动，查询结果可能被客户端发给模型。

外部助手可用 `atlas-cleanup.cmd list` 查询旧版候选，或用 `propose` 提交建议供人工审核。详见[命令说明](RELEASE-0.9.0.md#外部-agent)。

## Development

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m unittest discover -q
.\.venv\Scripts\python.exe -B benchmark.py
```

The benchmark uses temporary fixtures and reports median milliseconds for an 800-file rescan and a synthetic 20,000-entry catalog. MCP measurements use a warm catalog. The commit case measures a no-change save. Results depend on local hardware, antivirus and filesystem cache.

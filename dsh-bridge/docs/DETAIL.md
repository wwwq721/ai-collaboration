# AI 协作桥

把 DSH 的原聊天接入 `ai-collaboration` 协作包。其他设备上的 AI 经 Tailscale 联系本机协作后台，再把消息送到指定 DSH 会话。DSH 根据正文决定是否回信。

## 它做什么

- 在本机回环地址上提供五个带令牌的路由：会话目录、新建会话、单会话状态、投递消息、健康检查。
- 投递时调用 DSH 的 Host 会话服务，把消息作为一条用户消息加入指定原聊天；空闲会话会被唤醒，冷会话会被恢复。
- 新建会话时调用同一个 Host 服务的 `create`：和人在桌面点「新对话」是同一条路径，建完可以立刻投递首信，回执里带回新会话编号。带上 `cwd` 时新会话就落在那一个目录，协作包随后用桌面自己的记录核对实际目录。
- 按协作包传来的消息号去重，重复投递不会产生第二条消息。
- 向 DSH 技能目录登记一个 `ai-collaboration` 技能，任何会话都能加载它，看清目标地址格式、发信命令和回执判读，不必由用户转述。
- 给 DSH 登记一个 `a2a_send` 工具：在 Host 进程里调用协作包的 `send.py`，所以处在受限沙箱里的会话也能发信，返回同一份回执 JSON。
- 只暴露会话编号、标题和忙闲；不读取、不返回会话正文，也不改写协作包的业务逻辑。

## 安装与配置

安装、最小配置和常见失败见 [DSH 侧从零接入](INSTALL.md)；协作包侧的收发与排查见根目录的 [DSH 收件](../../程序修改说明.md#dsh-收件)。

1. 在 DSH 的插件页选择“添加本地插件”，指向协作包安装目录下的 `dsh-bridge` 文件夹；或在 DSH 里让助手用 `plugin_manager install_bundle` 安装该目录。
2. 首次激活时，桥会在本机生成一个共享令牌文件，并持续写出自己的监听地址（只在这些位置，不进入公开包）：
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.token`
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.json`（含 `protocol`、`base_url`、`bridge_version`、`written_at`）
3. 协作包不保存桥配置，只读上面两个文件。DSH 换端口或重启后桥会重写状态文件，包侧下一次调用自动跟到新地址，不需要改 `local.json`。
4. 同一插件同时登记 `ai-collaboration` 技能：正文取自本包的 `skill/SKILL.md`，插件按自身位置向上找到协作包根目录，把绝对路径写进技能正文。DSH 里任何会话都能在技能目录看到它并按需加载；找不到包根时（插件被复制安装到 profile 之外）技能正文会提示向用户确认目录，桥本身不受影响。
5. 同一插件还登记 `a2a_send` 工具。日常填写 `to`、`text`。需要等对话空闲时可用 `waitIdle`，新建对话时可用 `create_options` 指定工作区、模型和权限。顶层 `workspace` 也可用于选择工作区，按需配合 `reuse` 复用本机 WorkBuddy 分区的原聊天。工具通过宿主调用 `scripts/send.py --stdin`，沿用协作包的地址和回执。
6. 目标是本机 DSH 会话时，`a2a_send` 先走同机快路径：直接调用桥自己的 `POST /collab/dsh/v1/messages`（回环 + 令牌），不启动 Python、不经过协作包中心，也不做设备发现。回执带 `route: "loopback"`，中心的 `replies` 台账里没有这条记录；对方会话照常收到同样的【AI 来信】。快路径失败（会话不存在、不是普通会话、桥不可达）时自动退回包路径。
7. 需要本机后台时，`a2a_send` 按需调用既有启动脚本。`a2a_start` 可单独启动并核对状态。后台仍由协作包管理，宿主按 Windows 当前策略运行脚本。

## 技能

技能名 `ai-collaboration`，来源标记为 `runtime`，模型与用户都可调用。内容覆盖：目标地址三段式与简称、`new:` 新建、`--list` 发现设备、`a2a_send` 工具与 `--queue`/`--wait-idle` 发信命令、回执状态判读、来信回法、边界。技能正文随插件目录一起更新，DSH 重载插件后生效。

## 协议

`GET /collab/dsh/v1/health` 返回协议版本和能力。`features` 中的 `workspace`、`create_workspace`、`read_only` 和 `session_model` 对应宿主当前提供的选项。`POST /collab/dsh/v1/sessions` 接受工作区名称或编号、`new:名称`、会话模型与 `read-only`。已有 `cwd`、`agentPreset` 适用原调用。只有核对归属和请求设置之后才提交首信。`GET /collab/dsh/v1/sessions` 返回会话目录，`GET /collab/dsh/v1/sessions/<id>` 返回单个会话状态。`POST /collab/dsh/v1/messages` 投递一条消息。请求必须带 `X-Collab-Token`，只接受本机回环 Host。

单条查询和投递从宿主实时目录解析请求中的目标编号。DSH 的 UUID 可带 `session-` 前缀，也可省略。发件工具从宿主取得并核验调用者的原聊天，再交由协作包封装来源，正文保留原样。

## 边界

- 只投递文本；卡片、工具调用和附件不作为来信入口。
- 具备权限预设服务的宿主只接受实际为 `read-only` 且禁止提权的组合，设置后由宿主回读确认。模型选择通过该聊天的原生 Agent 写入，只影响该聊天。已登记的工作路径和 ACP 模型选择继续可用。 [新建及模型选项](../../程序修改说明.md#新建对话的位置与权限) · [DSH 权限预设](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/permission-presets.md)
- 来信以用户消息显示。来信开头包含来源软件和来源对话。
- 依赖 DSH 的 `sessionController` 与 `webServer` 两个 Host 服务。DSH 升级后需要复核这两个接口。
- 桥不保存消息内容；令牌只在桥进程和协作包读取的私密文件之间使用，不写日志、不回显。

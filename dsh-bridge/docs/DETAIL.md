# AI 协作桥

把 DSH 的原聊天接入 `ai-collaboration` 协作包。其他设备上的 AI 经 Tailscale 联系本机协作后台，再把消息送到指定 DSH 会话。DSH 根据正文决定是否回信。

## 它做什么

- 在本机回环地址上提供五个带令牌的路由：会话目录、新建会话、单会话状态、投递消息、健康检查。
- 投递时调用 DSH 的 Host 会话服务，把消息作为一条用户消息加入指定原聊天；空闲会话会被唤醒，冷会话会被恢复。
- 新建会话时调用同一个 Host 服务的 `create`：和人在桌面点「新对话」是同一条路径，建完可以立刻投递首信，回执里带回新会话编号。带上 `cwd` 时新会话就落在那一个目录，协作包随后用桌面自己的记录核对实际目录。

### 会话编号的两种写法

桌面登记的原聊天编号，有的带 `session-` 前缀，有的是裸编号；单条查询只认登记时的那个写法，另一种会被当成「不存在」。所以同一封信对不同编号写法要给同一结果：

- 投递路由按「同一条聊天」匹配：请求里的 `sessionId`、可选的 `registeredSession`，以及两者去掉前缀后的写法，任一命中就投给登记的那个编号。
- 工具发出的信里，「来源对话」一行用宿主真正登记的写法。工具取不到调用方身份时，读插件自己留下的会话快照（默认 `%LOCALAPPDATA%\ai-collaboration\dsh-sessions.json`，每次列目录或建聊时刷新）；快照里也没有的名字不冒充地址，信头只写「来源 dsh」并注明不回信也可以。
- 走协作包（非本机回环）时，投递信封里的来源地址写四段 `chat://本机设备名/dsh/登记编号`：收件方对 DSH 来源只认四段地址，裸编号会被判「来源对不上」而整封信不投递。本机回环那一路由桥自己按请求认证来源，不受这条限制。
- 桥路由能从请求本身知道调用方，所以桥里没有「当前会话」这个概念；插件也不拿工具状态文件推断身份。
- 按协作包传来的消息号去重，重复投递不会产生第二条消息。
- 向 DSH 技能目录登记一个 `ai-collaboration` 技能，任何会话都能加载它，看清目标地址格式、发信命令和回执判读，不必由用户转述。
- 给 DSH 登记一个 `a2a_send` 工具：在 Host 进程里调用协作包的 `send.py`，所以处在受限沙箱里的会话也能发信，返回同一份回执 JSON。
- 协作后台（a2a 中心）没在跑时，`a2a_send` 先在 Host 进程里执行包内的 `a2a.ps1 -Mode Start` 把它拉起来再发；另登记一个 `a2a_start` 工具单独做这件事。启动仍交给包自己的脚本，桥不写 `runtime/a2a-service.json`，否则包侧的 `-Mode Stop` 会认不出这个进程。
- 只暴露会话编号、标题和忙闲；不读取、不返回会话正文，也不改写协作包的业务逻辑。

## 安装与配置

安装、最小配置和常见失败见 [DSH 侧从零接入](INSTALL.md)；协作包侧的收发与排查见根目录的 [DSH 收件](../../程序修改说明.md#dsh-收件)。

1. 在 DSH 的插件页选择“添加本地插件”，指向协作包安装目录下的 `dsh-bridge` 文件夹；或在 DSH 里让助手用 `plugin_manager install_bundle` 安装该目录。
2. 首次激活时，桥会在本机生成一个共享令牌文件，并持续写出自己的监听地址（只在这些位置，不进入公开包）：
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.token`
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.json`（含 `protocol`、`base_url`、`bridge_version`、`written_at`）
3. 协作包不保存桥配置，只读上面两个文件。DSH 换端口或重启后桥会重写状态文件，包侧下一次调用自动跟到新地址，不需要改 `local.json`。
4. 同一插件同时登记 `ai-collaboration` 技能：正文取自本包的 `skill/SKILL.md`，插件按自身位置向上找到协作包根目录，把绝对路径写进技能正文。DSH 里任何会话都能在技能目录看到它并按需加载；找不到包根时（插件被复制安装到 profile 之外）技能正文会提示向用户确认目录，桥本身不受影响。
5. 同一插件还登记五个工具，覆盖协作包命令行里的发现、发信、回执、诊断和起后台：`a2a_send`（`to`、`text` 或 `file`，可选 `waitIdle`、`workspace`、`reuse`、`model`、`permission`、`delivery`）、`a2a_list`（在线设备与各设备软件名）、`a2a_status`（按 `messageId` 查本原聊天发出的回执）、`a2a_check`（可选 `software` 依赖诊断）、`a2a_start`（跑 `a2a.ps1 -Mode Start` 并确认就绪）。每个都走 Host 进程启动 `scripts/send.py`，因此不受会话命令行沙箱的文件和管道限制；参数与命令行一一对应（`workspace`↔`--workspace`、`reuse`↔`--reuse`、`model`↔`--model`、`permission`↔`--permission`、`file`↔`--file`、`delivery`↔`--delivery`、`waitIdle`↔`--wait-idle`，0 秒同时带 `--queue`）。`--stdin` 与新建选项不能混用，所以正文走文件时选项改由命令行参数传；`reuse` 缺 `workspace`、选项配非 `new:` 目标时工具直接回 `not_sent` 而不发。工具与技能共用同一套地址与回执语义，包根目录找不到时不登记。
6. 目标是本机 DSH 会话时，`a2a_send` 先走同机快路径：直接调用桥自己的 `POST /collab/dsh/v1/messages`（回环 + 令牌），不启动 Python、不经过协作包中心，也不做设备发现。回执带 `route: "loopback"`，中心的 `replies` 台账里没有这条记录；对方会话照常收到同样的【AI 来信】。快路径失败（会话不存在、不是普通会话、桥不可达）时自动退回包路径。

## 技能

技能名 `ai-collaboration`，来源标记为 `runtime`，模型与用户都可调用。内容覆盖：目标地址三段式与简称、`new:` 新建、`--list` 发现设备、`a2a_send` 工具与 `--queue`/`--wait-idle` 发信命令、回执状态判读、来信回法、边界。技能正文随插件目录一起更新，DSH 重载插件后生效。

## 协议

`GET /collab/dsh/v1/health` 返回协议版本和能力（`features.create` 表示能否新建会话）；`GET /collab/dsh/v1/sessions` 返回会话目录；`POST /collab/dsh/v1/sessions` 新建一个会话（可带 `cwd`、`agentPreset`，带 `text` 时同一次调用投递首信并返回 `sessionId`）；`GET /collab/dsh/v1/sessions/<id>` 返回单个会话状态；`POST /collab/dsh/v1/messages` 投递一条消息。请求必须带 `X-Collab-Token`，只接受本机回环 Host。

## 边界

- 只投递文本；卡片、工具调用和附件不作为来信入口。
- 普通新建由桥创建一个空白会话，接着发送首信。需要选择工作目录或模型时，协作后台调用本机 DSH ACP 命令行，再用桥发送首信。未提供位置时沿用 DSH 的默认工作目录。 [新建及模型选项](../../程序修改说明.md#新建对话的位置与权限)
- 来信以用户消息显示。来信开头包含来源软件和来源对话。
- 依赖 DSH 的 `sessionController` 与 `webServer` 两个 Host 服务。DSH 升级后需要复核这两个接口。
- 桥不保存消息内容；令牌只在桥进程和协作包读取的私密文件之间使用，不写日志、不回显。

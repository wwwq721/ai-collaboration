# DSH 侧从零接入

这份说明只依赖仓库本身，不依赖任何人的个人上下文。按顺序做完，本机 DSH 就能通过协作包收发原聊天消息。

读者假设：一台 Windows 电脑，已装好并能正常使用 DSH；仓库已克隆到本机。

相关文档：日常收发、回执与排查看协作包根目录 `程序修改说明.md` 的“DSH 收件”一节（[打开](../../程序修改说明.md#dsh-收件)）；桥的接口、协议和边界看同目录的 `DETAIL.md`（[打开](DETAIL.md)）。

## 1. 前置条件

- DSH 需要提供 `webServer`、`sessionController` 两个 Host 服务，并有 `ctx.inject`。桥靠它们注册回环路由、读取会话列表与忙闲、把消息投进原聊天。DSH 升级后要复核这两个接口还在。
- 不需要单独装 Node：桥跑在 DSH 自带运行时里，`dsh-bridge/` 没有需要 `npm install` 的依赖。
- 协作包的 Python 环境要就绪（仓库下的 `.a2a-env`，由 `a2a.ps1 -Mode Install` 准备）。

## 2. 安装桥（只做一次）

两种方式任选：

- DSH 插件页 → 添加本地插件 → 选到本仓库的 `dsh-bridge` 文件夹；
- 或让 DSH 里的助手用 `plugin_manager install_bundle` 安装，目标填本仓库的 `dsh-bridge` 目录。

装完后确认插件页里这个桥处于启用状态。之后 DSH 每次启动都会自动加载；DSH 换端口或重启，桥会自己重写登记文件，协作包下一次调用自动跟到新地址，不用改配置。

同一个插件还把一个名叫 `ai-collaboration` 的技能和一个名叫 `a2a_send` 的工具登记进 DSH：任何 DSH 会话都能看到“怎么给别的设备和软件发信、地址怎么写、回执怎么判读”，不用你逐句交代；`a2a_send` 由 Host 进程执行，会话即使在受限沙箱里也能用。技能正文来自本包的 `dsh-bridge/skill/SKILL.md`，插件按自己的位置向上找到协作包根目录，把绝对路径写进去；插件被复制安装、找不到包根时，技能正文会提示向用户确认目录，工具不登记，桥本身照常工作。改技能正文后重载插件即可生效。

## 3. 桥会自己写出两个文件

| 文件 | 内容 |
| --- | --- |
| `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.token` | 共享令牌，只有本机进程读 |
| `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.json` | `protocol`（当前为 1）、`base_url`、`bridge_version`、`written_at` |

这两个文件是协作包得知桥地址的唯一来源。不要把令牌写进 `local.json`、聊天正文、日志或 Git；包侧也不保存桥配置。

## 4. 协作包侧的最小配置

1. `local.json` 的 `python` 指向本仓库的 `.a2a-env\Scripts\python.exe`，不要指向系统 Python 或嵌入式 Python（否则辅助进程导入不到包内模块）。
2. 打开原聊天消息模式：`a2a.native_chat_protocol` 设为 `2`；启用私网后协议号也可写在 `network` 段。私网后台缺这个协议号会拒绝启动。
3. 按主手册完成私网接入（`a2a.ps1 -Mode Install` 之后启用 Tailscale 私网）。完成后 `local.json` 里应有 `"network": {"mode": "tailnet", "tailnet_port": 18444}`，`device_id` 是 `ts-` 开头的设备编号。
4. 私网模式会退役旧配对：`a2a.tokens` 只保留 `local`，`peers.json` 只留外部 A2A 条目，旧版临时回信路由不再注册。用 `enable-tailnet` 切换时这几项会自动处理；手工改配置时要照做。
5. 启动后台：`a2a.ps1 -Mode Start`；`a2a.ps1 -Mode Status` 应返回 `running`，健康信息里带 `tailnet: true`。

## 5. 核对与验收

依赖自检（只读本地文件，不连宿主）：

~~~cmd
.a2a-env\Scripts\python.exe -X utf8 -B scripts\send.py --check --software dsh
~~~

输出 `"state": "ready"`，且 `checks.dependencies.items` 里 `dsh_bridge_address`、`dsh_bridge_token`、`dsh_bridge_bundle` 全为 `true`。

再看发现结果，本机那一条的 `software` 里应含 `dsh`（桥已登记且令牌文件存在时，适配器才会把它算作已安装）：

~~~cmd
.a2a-env\Scripts\python.exe -X utf8 -B scripts\send.py --list
~~~

会话编号就是 DSH 的会话 id（形如 `session-<uuid>`），在 DSH 界面打开该会话时地址栏可见；桥的目录接口也返回 id 与标题，地址也可以写成 `设备名/dsh/会话标题`。真实自测发一条本机消息：

~~~cmd
.a2a-env\Scripts\python.exe -X utf8 -B scripts\send.py "chat://<本机设备编号>/dsh/<会话编号>" "自测：收到请忽略。"
~~~

收据为 `accepted / native_host` 表示桥已把消息交给宿主；对应会话里应出现一条正文以“【AI 来信，来自 …】”开头的用户消息。空闲会话会被唤醒，冷会话会被恢复，重复消息按消息号去重。

跨设备时把设备编号换成对方那台的编号，两边都要在同一 Tailscale 私网内并且后台在运行。

技能验收：在任意 DSH 会话里查看技能列表，应看到 `ai-collaboration`；让它加载后，正文里的“包目录”应是本包的真实绝对路径，且不残留 `{{package_root}}` 字样。技能不在列表里时，先确认插件是启用状态，再重载插件；桥的登记文件和 `/health` 检查与技能无关，可以分开判断。

工具验收：在 DSH 会话里直接调用 `a2a_send`（`to` 填本机另一个会话的 `chat://…/dsh/<会话编号>`，`text` 填测试正文），应返回一行回执 JSON，而不是模型请求报 `Invalid schema for function 'a2a_send'`。目标是本机会话时回执带 `route: "loopback"`，表示走的是同机快路径、没经过协作包中心；出现 `Invalid schema` 说明插件版本太旧，换成当前目录里的 `dsh-bridge`。

## 6. 常见失败

| 现象 | 处理 |
| --- | --- |
| `DSH 桥尚未登记…未发送` | 桥没装、没启用，或 DSH 没起来。先看第 3 节两个文件是否存在，再确认桥的 `/collab/dsh/v1/health` 返回 200 |
| `DSH 桥协议版本与本包不匹配，未发送` | 桥与包版本不配对，更新其中一端 |
| 投递报会话不存在 | 会话编号写错或会话已删；重新取 id |
| 收据是 `queued` | 目标会话正在跑，桥按队列投递，不是失败 |
| `new:本机/dsh` 被拒 | 桥没有登记 `create` 能力：确认插件是当前版本、DSH 已重载，然后 `a2a.ps1 -Mode Stop/Start` 让后台读到新的能力声明 |
| `--list` 里有设备但清单缺 `dsh` | 该机的桥没登记或令牌文件缺失，按第 3 节核对 |
| `--list` 完全看不到某台设备 | 那台的私网入口或后台没起来；先查该机 `a2a.ps1 -Mode Status` 和 `tailscale serve status` |
| 技能列表里没有 `ai-collaboration` | 插件未启用或加载失败；先看插件页状态与 DSH 日志里的 `ai-collaboration-bridge` 警告 |
| 模型请求报 `Invalid schema for function 'a2a_send'` | 插件版本过旧，`a2a_send` 的 `parameters` 缺少 `type: object`；换成当前 `dsh-bridge` 后重载 |
| 更新包之后不生效 | 重启 DSH，让桥的 JS 重新加载 |

## 7. 边界

- 只投递文本；卡片、工具调用、附件不作为来信入口。
- 不读会话正文，也不碰 DSH 浏览器的 `/api`；桥只暴露会话编号、标题和忙闲。
- 注入的是普通用户消息，界面上与人工输入同形，只靠正文开头的来源框区分。
- 桥不保存消息内容；令牌只在桥进程和协作包读取的私密文件之间使用。

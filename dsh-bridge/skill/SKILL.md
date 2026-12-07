# AI 协作：给别的设备和软件的原聊天发信

用本机协作包，把一条消息发进另一台设备、另一个软件里已经存在的原聊天，并核对它是否真的落到对方聊天里。

包目录：`{{package_root}}`

## 什么时候用

- 需要请另一台电脑上的 AI 干活或问它问题：Codex、WorkBuddy、Minis，或那台机器上的 DSH。
- 收到以 `【A2A 来信，来自 …】` 开头的消息，要回信。
- 需要确认刚才那条消息到没到。

## 目标地址

完整地址固定三段：`chat://设备编号/软件/原聊天编号`。

- 设备编号：`ts-` 开头的私网设备号，也可以是设备别名；
- 软件：`codex`、`workbuddy`、`dsh`、`minis`；
- 原聊天编号：对方软件里的会话 id。

也可以写简称，交给目录去解析（只有唯一命中才会发）：

- `本机/dsh/会话标题`、`pc-main/codex/会话标题`、`codex/会话标题`；
- 新聊天：`new:pc-main/codex`、`new:本机/workbuddy`、`new:本机/dsh`。DSH 由桥在宿主里建一个空白会话再投首信，回执与 `--status` 都会带回新会话地址。

## 先看有哪些设备和软件

~~~powershell
$pkg = '{{package_root}}'
& "$pkg\.a2a-env\Scripts\python.exe" -X utf8 -B "$pkg\scripts\send.py" --list
~~~

输出每台设备的设备编号、别名和 `software`。目标软件不在清单里就不要发。

## 发信

先复用本机已有的、能向目标原聊天送信并唤醒对方的入口；DSH 侧没有第二条原生入口，目标在别的软件或别的设备时用本包这套命令。使用时只填目标对话和正文；希望对方回信，就在正文里说明要什么。

本机 DSH 会话优先调用 `a2a_send` 工具：它由插件在宿主进程里执行，不受会话命令行沙箱限制，参数是 `to`、`text`，可选 `waitIdle`（省略即排队）。

目标是本机另一个 DSH 会话（`chat://<本机设备号>/dsh/<会话编号>`）时，工具直接调桥的回环路由，不经过协作包中心，也不做设备发现；回执会多一个 `route: "loopback"`，中心台账里查不到这条，但对方会话里照样能看到来信。其他目标仍走下面的命令行（或工具内部同一个包路径）：

~~~powershell
& "$pkg\.a2a-env\Scripts\python.exe" -X utf8 -B "$pkg\scripts\send.py" "chat://ts-xxxx/codex/<会话编号>" "<正文>" --debug --queue
~~~

- `--queue`：目标在跑也直接排进它的队列，不空等（推荐）。等价于 `--wait-idle 0`。
- `--wait-idle N`：最多等目标空闲 N 秒（省略时按本机配置，默认 300 秒），等不到就 `not_sent`。
- `--file <路径>`：把发件端的 UTF-8 文件当正文发过去，正文里就不用贴文件内容。
- 命令打印一行 JSON：`{"state": "...", "message_id": "...", "stage": "..."}`。
- 发之前确认协作包后台在跑：`a2a.ps1 -Mode Status` 应返回 `running`，否则 `a2a.ps1 -Mode Start`。

## 判读回执

~~~powershell
& "$pkg\.a2a-env\Scripts\python.exe" -X utf8 -B "$pkg\scripts\send.py" --status --message-id <消息编号>
~~~

| state | 含义 | 处理 |
| --- | --- | --- |
| `accepted` | 已进入对方原聊天，`stage: native_host` 表示对方宿主接纳 | 完成 |
| `accepted` + `route: "loopback"` | 同机 DSH 会话，直接由桥投递，没经过中心 | 完成，中心查不到这条 |
| `queued` | 对方在忙，消息排在队列里 | 稍后再查 |
| `waiting` / `relay` | 还在路上；目标会话正在跑时消息已排队，队列在它空闲后继续 | 过一会儿再查，别重发 |
| `not_sent` | 没有发出去 | 核对目标后重发 |
| `uncertain` | 结果不明 | 先看对方聊天，别盲目重发 |

## 发信失败先看这里

- `本机后台无法查询 Tailscale 客户端`：当前进程读不到 Tailscale 的本地接口（受限沙箱会拦它的命名管道，`--list` 也会是同一句）。换到非受限环境或请用户代跑，别反复重试。
- 只显示“发送失败”四个字：这层文案会盖掉原始原因，加 `--debug` 再跑一次。
- `当前 Codex 收件入口只验证过本机`：跨设备 Codex 不在本包支持范围内，改发给对方的 DSH 或 WorkBuddy。
- `等待 DSH 当前轮结束超时`：目标会话一直在跑；改用 `--queue`（或工具的 `waitIdle: 0`）。
- 回执 `not_sent` 但对方说收到了：后台还在核对投递许可，别重发，先看对方聊天。
- `协作包后台没有运行`：跑 `a2a.ps1 -Mode Start`，再用 `-Mode Status` 确认。

## 收到来信怎么回

来信正文末尾会写“回信给 chat://…”。把那个地址原样当目标，正文写回复，用法与发信相同。

## 边界

- 只投文本；不读取、不修改对方的会话内容。
- `new:` 只建空白普通会话，不改权限、不改已有会话设置；不指定工作目录时沿用 DSH 默认目录。
- 桥地址和令牌在 `%LOCALAPPDATA%\ai-collaboration\`，不要打印、不要提交。
- 跨设备用完整地址或 `new:` 最稳；按标题找对方聊天依赖对方的目录接口，可能不可用。

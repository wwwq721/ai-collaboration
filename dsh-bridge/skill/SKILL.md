# AI 协作

优先复用能向指定原聊天送信并唤醒对方的本地入口。会话命令行受限时直接调用 `a2a_send`，日常只填 `to` 和 `text`。需要对方回信时写进正文。收到来信后按正文决定是否向来源对话回信。

目标可用 `chat://设备/软件/会话编号` 或唯一匹配的 `设备/软件/标题`。新建用 `new:设备/软件`，按回执地址续聊。需要选位置、模型或权限时填 `create_options`。复用本机 WorkBuddy 已有分区时，加 `workspace` 和 `reuse: true`。

跨设备发送已有长正文时用 `file` 指定本机发件聊天工作区内的 UTF-8 文件。同一台电脑可在正文里直接给文件路径。默认尽快投递，已有聊天可用 `delivery` 选择 `insert` 或 `wait`。

按需调用 `a2a_list` 查设备和软件、`a2a_status` 按 `messageId` 查本聊天发出的回执、`a2a_check` 查依赖、`a2a_start` 启动本机后台。回执带 `route: loopback` 时直接在目标 DSH 聊天核对。

更多参数和排查方法见包目录 `{{package_root}}` 中的 `SKILL.md`。

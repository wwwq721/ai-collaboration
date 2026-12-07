# AI 协作桥

把 DSH 的原聊天接入 `ai-collaboration` 协作包。其他设备上的 AI 经 Tailscale 联系本机协作后台，再把消息送到指定 DSH 会话。DSH 根据正文决定是否回信。

## 它做什么

- 在本机回环地址上提供四个带令牌的路由：会话目录、单会话状态、投递消息、健康检查。
- 投递时调用 DSH 的 Host 会话服务，把消息作为一条用户消息加入指定原聊天；空闲会话会被唤醒，冷会话会被恢复。
- 按协作包传来的消息号去重，重复投递不会产生第二条消息。
- 只暴露会话编号、标题和忙闲；不读取、不返回会话正文，也不改写协作包的业务逻辑。

## 安装与配置

安装、最小配置和常见失败见 [DSH 侧从零接入](INSTALL.md)；协作包侧的收发与排查见根目录的 [DSH 收件](../../程序修改说明.md#dsh-收件)。

1. 在 DSH 的插件页选择“添加本地插件”，指向协作包安装目录下的 `dsh-bridge` 文件夹；或在 DSH 里让助手用 `plugin_manager install_bundle` 安装该目录。
2. 首次激活时，桥会在本机生成一个共享令牌文件，并持续写出自己的监听地址（只在这些位置，不进入公开包）：
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.token`
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.json`（含 `protocol`、`base_url`、`bridge_version`、`written_at`）
3. 协作包不保存桥配置，只读上面两个文件。DSH 换端口或重启后桥会重写状态文件，包侧下一次调用自动跟到新地址，不需要改 `local.json`。

## 协议

`GET /collab/dsh/v1/health` 返回协议版本和能力。`GET /collab/dsh/v1/sessions` 返回会话目录。`GET /collab/dsh/v1/sessions/<id>` 返回单个会话状态。`POST /collab/dsh/v1/messages` 投递一条消息。请求必须带 `X-Collab-Token`，只接受本机回环 Host。

## 边界

- 只投递文本；卡片、工具调用和附件不作为来信入口。
- 协作包使用本机 DSH ACP 命令行创建会话和选择模型，通过关闭并恢复同一会话核对保存的模型，再由桥向该会话发送首信。 [新建及模型选项](../../程序修改说明.md#新建对话的位置与权限)
- 注入的是用户消息。界面上靠来源软件和来源对话两项标识外部来信。
- 依赖 DSH 的 `sessionController` 与 `webServer` 两个 Host 服务。DSH 升级后需要复核这两个接口。
- 桥不保存消息内容；令牌只在桥进程和协作包读取的私密文件之间使用，不写日志、不回显。

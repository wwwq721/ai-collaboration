# AI 协作桥

把 DSH 的原聊天接入 `ai-collaboration` 协作包：其他设备上的 AI 通过协作中心把消息送到本机 DSH 的指定会话，DSH 侧收到后按正文决定是否回信。

## 它做什么

- 在本机回环地址上提供四个带令牌的路由：会话目录、单会话状态、投递消息、健康检查。
- 投递时调用 DSH 的 Host 会话服务，把消息作为一条用户消息加入指定原聊天；空闲会话会被唤醒，冷会话会被恢复。
- 按协作包传来的消息号去重，重复投递不会产生第二条消息。
- 只暴露会话编号、标题和忙闲；不读取、不返回会话正文，也不改写协作包的业务逻辑。

## 安装与配置

1. 在 DSH 的插件页选择“添加本地插件”，指向协作包安装目录下的 `dsh-bridge` 文件夹；或在 DSH 里让助手用 `plugin_manager install_bundle` 安装该目录。
2. 首次激活时，桥会在本机生成一个共享令牌文件和一个状态文件（只在这些位置，不进入公开包）：
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.token`
   - `%LOCALAPPDATA%\ai-collaboration\dsh-bridge.json`
3. 协作包的 `local.json` 增加可选键：

   ```json
   "dsh_bridge": {
     "base_url": "http://127.0.0.1:49785",
     "token_file": "C:\\Users\\<你>\\AppData\\Local\\ai-collaboration\\dsh-bridge.token",
     "timeout": 30
   }
   ```

   省略 `base_url` 时读状态文件里的实际监听地址；省略 `token_file` 时用上面的默认路径。

## 协议

`GET /collab/dsh/v1/health` 返回协议版本和能力；`GET /collab/dsh/v1/sessions` 返回会话目录；`GET /collab/dsh/v1/sessions/<id>` 返回单个会话状态；`POST /collab/dsh/v1/messages` 投递一条消息。请求必须带 `X-Collab-Token`，只接受本机回环 Host。

## 边界

- 只投递文本；卡片、工具调用和附件不作为来信入口。
- 不创建会话：`new:本机/dsh` 会被明确拒绝，请先用已有会话的标题或 `chat://` 完整地址。
- 注入的是用户消息；界面上与用户自己输入的消息同形，靠正文开头的来源框区分。
- 依赖 DSH 的 `sessionController` 与 `webServer` 两个 Host 服务。DSH 升级后需要复核这两个接口。
- 桥不保存消息内容；令牌只在本机进程和协作包的私密配置之间使用，不写日志、不回显。
